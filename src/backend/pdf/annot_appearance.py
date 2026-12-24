"""How annotations are drawn: the /AP streams for text boxes, callouts, stamps,
text markup, lines, shapes and ink."""
import base64
import logging
import math
from pdf.page_geometry import _display_rect_to_raw, _raw_rect_to_display, _xform_pdf_points

logger = logging.getLogger(__name__)


def _read_color_arr(v):
    """Read a PDF colour array → [r,g,b] (0..1) or None. Handles gray/rgb/cmyk-ish."""
    if v is None:
        return None
    if hasattr(v, 'get_object'):
        v = v.get_object()
    try:
        c = [float(x) for x in v]
    except Exception:
        return None
    if len(c) >= 3:
        return c[:3]
    if len(c) == 1:
        return [c[0], c[0], c[0]]
    return None


# Helvetica glyph widths per 1000 units of em (Adobe AFM standard metrics).
# Used for word-wrap width measurement when editing FreeText annotations.
_HELVETICA_W = {
    ' ':278,'!':278,'"':355,'#':556,'$':556,'%':889,'&':667,"'":222,
    '(':333,')':333,'*':389,'+':584,',':278,'-':333,'.':278,'/':278,
    '0':556,'1':556,'2':556,'3':556,'4':556,'5':556,'6':556,'7':556,
    '8':556,'9':556,':':278,';':278,'<':584,'=':584,'>':584,'?':556,
    'A':667,'B':667,'C':722,'D':722,'E':667,'F':611,'G':778,'H':722,
    'I':278,'J':500,'K':667,'L':556,'M':833,'N':722,'O':778,'P':667,
    'Q':778,'R':722,'S':667,'T':611,'U':722,'V':667,'W':944,'X':667,
    'Y':667,'Z':611,
    'a':556,'b':611,'c':556,'d':611,'e':556,'f':333,'g':611,'h':611,
    'i':278,'j':278,'k':556,'l':278,'m':889,'n':611,'o':611,'p':611,
    'q':611,'r':389,'s':556,'t':333,'u':611,'v':556,'w':778,'x':556,
    'y':556,'z':500,
    '\xa0':278,            # non-breaking space ≈ regular space width
}


def _w_pts(ch, size):
    """Approximate character width in points (Helvetica metrics, safe default 500)."""
    return _HELVETICA_W.get(ch, 500) / 1000.0 * size


def _pdf_unescape(s):
    """Decode a PDF literal-string body (the bytes between the parens)."""
    import re
    out, i, n = [], 0, len(s)
    while i < n:
        c = s[i]
        if c == '\\' and i + 1 < n:
            nxt = s[i + 1]
            simple = {'n': '\n', 'r': '\r', 't': '\t', 'b': '\b',
                      'f': '\f', '(': '(', ')': ')', '\\': '\\'}
            if nxt in simple:
                out.append(simple[nxt]); i += 2; continue
            m = re.match(r'[0-7]{1,3}', s[i + 1:])
            if m:
                out.append(chr(int(m.group(0), 8) & 0xFF))
                i += 1 + len(m.group(0)); continue
            if nxt in '\r\n':            # line continuation
                i += 2; continue
            out.append(nxt); i += 2; continue
        out.append(c); i += 1
    return ''.join(out)


def _parse_text_runs(inner):
    """Walk a text block's operators in order and return styled runs.

    Returns (runs, font_name, font_size, text_color) where runs is a list of
    {'text', 'font', 'size', 'color'} preserving the font alias / size / colour
    active for each shown string.  Original line breaks (Td/T*/Tm) are ignored —
    we re-wrap from scratch — but every Tf and colour change is captured so that
    bold/italic/colour runs survive the round-trip.
    """
    import re
    token = re.compile(r"""
        (?P<str>\((?:\\.|[^\\()])*\))\s*(?P<show>Tj|')      # (string) Tj | '
      | (?P<arr>\[(?:\\.|[^[\]\\])*\])\s*TJ                 # [ ... ] TJ
      | /(?P<font>[^\s/]+)\s+(?P<size>[-\d.]+)\s+Tf         # /F0 11 Tf
      | (?P<rr>[-\d.]+)\s+(?P<gg>[-\d.]+)\s+(?P<bb>[-\d.]+)\s+rg   # r g b rg
      | (?P<gray>[-\d.]+)\s+g\b                             # gray g
      | (?P<ck>[-\d.]+)\s+(?P<mk>[-\d.]+)\s+(?P<yk>[-\d.]+)\s+(?P<kk>[-\d.]+)\s+k
    """, re.VERBOSE)

    cur_font, cur_size, cur_color = None, None, '0 g'
    first_font, first_size, first_color = None, None, None
    runs = []

    def _emit(text):
        if not text:
            return
        runs.append({'text': text,
                     'font':  cur_font or 'Helvetica',
                     'size':  cur_size if cur_size is not None else 11.0,
                     'color': cur_color})

    for m in token.finditer(inner):
        if m.group('font') is not None:
            cur_font = m.group('font')
            try: cur_size = float(m.group('size'))
            except ValueError: cur_size = 11.0
            if first_font is None:
                first_font, first_size = cur_font, cur_size
        elif m.group('rr') is not None:
            cur_color = (f"{float(m.group('rr')):.4f} {float(m.group('gg')):.4f} "
                         f"{float(m.group('bb')):.4f} rg")
            if first_color is None: first_color = cur_color
        elif m.group('gray') is not None:
            cur_color = f"{float(m.group('gray')):.4f} g"
            if first_color is None: first_color = cur_color
        elif m.group('ck') is not None:
            cur_color = (f"{float(m.group('ck')):.4f} {float(m.group('mk')):.4f} "
                         f"{float(m.group('yk')):.4f} {float(m.group('kk')):.4f} k")
            if first_color is None: first_color = cur_color
        elif m.group('str') is not None:
            _emit(_pdf_unescape(m.group('str')[1:-1]))
        elif m.group('arr') is not None:
            # Concatenate the literal-string parts of a TJ array; ignore the
            # numeric kerning adjustments (small, not worth reconstructing).
            parts = re.findall(r'\((?:\\.|[^\\()])*\)', m.group('arr'))
            _emit(''.join(_pdf_unescape(p[1:-1]) for p in parts))

    return (runs,
            first_font or 'Helvetica',
            first_size if first_size is not None else 11.0,
            first_color or '0 g')


def _style_new_text(new_text, runs, default_style):
    """Map each character of *new_text* to a style, using the original runs.

    Aligns the visible run text against the (possibly edited) new text with
    difflib so that styling follows the words even when wrapping whitespace
    differs.  Inserted/edited characters inherit the style of the preceding
    character.  Returns a list of {'c', 'font', 'size', 'color'} dicts.
    """
    import difflib
    ap_styles = []
    for run in runs:
        for ch in run['text']:
            ap_styles.append({'font': run['font'], 'size': run['size'],
                              'color': run['color']})
    ap_plain = ''.join(ch for run in runs for ch in run['text'])

    styled = []
    sm = difflib.SequenceMatcher(None, ap_plain, new_text, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == 'equal':
            for k in range(j2 - j1):
                st = ap_styles[i1 + k]
                styled.append({'c': new_text[j1 + k], **st})
        elif tag in ('replace', 'insert'):
            if i1 > 0 and ap_styles:
                base = ap_styles[min(i1 - 1, len(ap_styles) - 1)]
            elif styled:
                base = styled[-1]
            else:
                base = default_style
            for k in range(j1, j2):
                styled.append({'c': new_text[k], 'font': base['font'],
                               'size': base['size'], 'color': base['color']})
        # tag == 'delete': original chars removed by the edit → drop
    return styled


def _wrap_styled(styled, avail_pts):
    """Word-wrap a styled-character list into lines, honouring per-char width.

    Hard breaks on '\\n'; soft-wraps words to fit avail_pts using each
    character's own font size for measurement.  Returns a list of lines, each a
    list of styled-char dicts (no trailing space chars).
    """
    def _w(ch):
        return _w_pts(ch['c'], ch['size'])

    lines = []
    # Split into paragraphs on hard newlines first.
    para = []
    paras = []
    for ch in styled:
        if ch['c'] == '\n':
            paras.append(para); para = []
        else:
            para.append(ch)
    paras.append(para)

    for pchars in paras:
        # Split paragraph into words on regular spaces (nbsp stays in-word).
        words, cur = [], []
        for ch in pchars:
            if ch['c'] == ' ':
                if cur:
                    words.append(cur); cur = []
            else:
                cur.append(ch)
        if cur:
            words.append(cur)

        if not words:
            lines.append([])               # preserve blank line
            continue

        line, line_w = [], 0.0
        for w in words:
            ww = sum(_w(c) for c in w)
            if not line:
                line, line_w = list(w), ww
            else:
                sp_size = line[-1]['size']
                sp_w = _w_pts(' ', sp_size)
                if line_w + sp_w + ww <= avail_pts:
                    line.append({'c': ' ', 'font': line[-1]['font'],
                                 'size': sp_size, 'color': line[-1]['color']})
                    line.extend(w); line_w += sp_w + ww
                else:
                    lines.append(line); line, line_w = list(w), ww
        lines.append(line)
    return lines


def _patch_freetext_ap_text(ann_obj, new_text, writer):
    """Patch a FreeText annotation's /AP with updated text.

    Reads the original /AP stream, keeps everything outside BT...ET
    (background fill, border, graphics state) and rebuilds only the text
    operators with accurate glyph-width wrapping.

    Creates a *new* XObject in the writer (rather than mutating in-place) so
    pypdf reliably writes all font resource references — this is what preserves
    bold/italic weight across saves.

    Returns True on success; caller falls back to _generate_freetext_ap.
    """
    import re
    from pypdf.generic import (DecodedStreamObject, DictionaryObject, NameObject)

    ap_ref = ann_obj.get('/AP')
    if ap_ref is None:
        return False
    if hasattr(ap_ref, 'get_object'):
        ap_ref = ap_ref.get_object()
    n_ref = ap_ref.get('/N')
    if n_ref is None:
        return False
    n_obj = n_ref.get_object() if hasattr(n_ref, 'get_object') else n_ref

    try:
        stream_str = n_obj.get_data().decode('latin-1')

        # Capture from the FIRST BT to the LAST ET so that appearances built
        # from several BT…ET blocks (one per colour/font run, as some producers
        # emit) are all re-flowed together rather than truncated.
        bt_m = re.search(r'\bBT\b', stream_str)
        et_all = list(re.finditer(r'\bET\b', stream_str))
        if not bt_m or not et_all:
            return False
        et_last = et_all[-1]

        before_bt = stream_str[:bt_m.start()]
        bt_block  = stream_str[bt_m.start():et_last.end()]
        after_et  = stream_str[et_last.end():]

        # ── Parse styled runs (font alias, size, colour per shown string) ──
        runs, font_name, font_size, text_color = _parse_text_runs(bt_block)

        # ── Text position: Td preferred, fall back to Tm e/f components ──
        td_m = re.search(r'([-\d.]+)\s+([-\d.]+)\s+Td', bt_block)
        tm_m = re.search(
            r'[-\d.]+\s+[-\d.]+\s+[-\d.]+\s+[-\d.]+\s+([-\d.]+)\s+([-\d.]+)\s+Tm',
            bt_block)
        pos_m = td_m or tm_m
        pos_x = float(pos_m.group(1)) if pos_m else 3.0
        pos_y = float(pos_m.group(2)) if pos_m else 3.0

        # ── Line leading ──────────────────────────────────────────────────
        tl_m   = re.search(r'([\d.]+)\s+TL', bt_block)
        line_h = float(tl_m.group(1)) if tl_m else round(font_size * 1.35, 2)

        # ── Available line width from the XObject's own /BBox ─────────────
        # CRITICAL: the text-start X (pos_x) is in the SAME coordinate space
        # as the BBox.  Many producers (Adobe et al.) do NOT normalise the
        # BBox to the origin — it is left in page space, e.g.
        # [rx1, ry1, rx2, ry2], and the text uses absolute page coords too.
        # The left inset is therefore (pos_x - bbox_x0), NOT pos_x.  Using
        # pos_x alone (assuming bbox_x0 == 0) collapses avail_w to a fraction
        # of the real width whenever bbox_x0 is large → text wraps far too
        # early.  patchwork's own appearances use bbox_x0 == 0, so this also
        # reduces to the previous behaviour for self-created annotations.
        bbox_ref = n_obj.get('/BBox')
        if hasattr(bbox_ref, 'get_object'):
            bbox_ref = bbox_ref.get_object()
        if bbox_ref and len(bbox_ref) >= 4:
            bbox_x0 = float(bbox_ref[0])
            xobj_w  = float(bbox_ref[2]) - bbox_x0
        else:
            bbox_x0 = 0.0
            rect_ref = ann_obj.get('/Rect')
            if hasattr(rect_ref, 'get_object'):
                rect_ref = rect_ref.get_object()
            xobj_w = (float(rect_ref[2]) - float(rect_ref[0])) if rect_ref else 200.0

        # Left inset of the text relative to the BBox's own left edge.
        left_margin = abs(pos_x - bbox_x0)
        # Subtract that inset on both sides (symmetric left/right margin).
        avail_w = xobj_w - left_margin * 2
        # Defensive clamp: if the geometry still yields an implausibly narrow
        # width (< 40% of the box), the position operator was probably in a
        # different space than the BBox — fall back to a small fixed margin so
        # we never wrap dramatically tighter than the box itself.
        if avail_w < xobj_w * 0.4:
            avail_w = max(10.0, xobj_w - 6.0)
        avail_w = max(10.0, avail_w)

        n_runs   = len(runs)
        n_styles = len({(r['font'], round(r['size'], 1)) for r in runs})
        logger.info(
            "[FREETEXT-WRAP] bbox_x0=%.2f xobj_w=%.2f pos_x=%.2f pos_y=%.2f "
            "left_margin=%.2f avail_w=%.2f font=%s size=%.2f from=%s "
            "runs=%d distinct_styles=%d text_len=%d",
            bbox_x0, xobj_w, pos_x, pos_y, left_margin, avail_w,
            font_name, font_size, ('Td' if td_m else 'Tm' if tm_m else 'default'),
            n_runs, n_styles, len(new_text))

        # ── Re-flow text while preserving each character's original style ──
        default_style = {'font': font_name, 'size': font_size, 'color': text_color}
        if runs:
            styled = _style_new_text(new_text, runs, default_style)
        else:
            # No parsed runs (unusual) → treat all text as the default style.
            styled = [{'c': c, **default_style} for c in new_text]
        wrapped = _wrap_styled(styled, avail_w)
        logger.info("[FREETEXT-WRAP] produced %d line(s): %r",
                    len(wrapped),
                    [''.join(c['c'] for c in ln) for ln in wrapped][:8])

        def _esc(s):
            return (s.replace('\\', '\\\\').replace('(', '\\(')
                     .replace(')', '\\)').replace('\r', '').replace('\n', ''))

        new_bt = ['BT', f'{line_h:.3f} TL']
        cur_f, cur_s, cur_c = None, None, None
        for li, line in enumerate(wrapped):
            # Position: first line absolute Td, subsequent lines T* (uses TL).
            new_bt.append(f'{pos_x:.3f} {pos_y:.3f} Td' if li == 0 else 'T*')
            # Group consecutive chars sharing font+size+colour into one Tj.
            seg = []
            seg_f = seg_s = seg_c = None
            def _flush():
                nonlocal cur_f, cur_s, cur_c, seg, seg_f, seg_s, seg_c
                if not seg:
                    return
                if (seg_f, seg_s) != (cur_f, cur_s):
                    new_bt.append(f'/{seg_f} {seg_s:.2f} Tf')
                    cur_f, cur_s = seg_f, seg_s
                if seg_c != cur_c:
                    new_bt.append(seg_c)
                    cur_c = seg_c
                new_bt.append(f'({_esc("".join(seg))}) Tj')
                seg = []
            for ch in line:
                if (ch['font'], ch['size'], ch['color']) != (seg_f, seg_s, seg_c):
                    _flush()
                    seg_f, seg_s, seg_c = ch['font'], ch['size'], ch['color']
                seg.append(ch['c'])
            _flush()
        new_bt.append('ET')

        new_bytes = (before_bt + '\n'.join(new_bt) + '\n' + after_et
                     ).encode('latin-1', errors='replace')

        # ── Create a new XObject in the writer (not in-place mutation) ────
        # Copying /Resources by reference keeps the original font dict
        # (including bold/italic) visible to pypdf when it writes the file.
        new_xobj = DecodedStreamObject()
        new_xobj.set_data(new_bytes)
        new_xobj[NameObject('/Type')]    = NameObject('/XObject')
        new_xobj[NameObject('/Subtype')] = NameObject('/Form')
        for key in ('/BBox', '/Resources', '/Matrix'):
            v = n_obj.get(key)
            if v is not None:
                new_xobj[NameObject(key)] = v

        new_n   = writer._add_object(new_xobj)
        new_ap  = writer._add_object(DictionaryObject({NameObject('/N'): new_n}))
        ann_obj[NameObject('/AP')] = new_ap
        logger.info("[FREETEXT-WRAP] patched /AP in place (success)")
        return True

    except Exception:
        logger.exception("[FREETEXT-WRAP] patch path FAILED — "
                         "falling back to full _generate_freetext_ap")
        return False


def _ap_upright_matrix(rotate):
    """Form-XObject /Matrix that keeps appearance content upright on a page with
    /Rotate `rotate`.  The content is authored upright in a w×h box; this rotates
    it by -rotate so the page's display rotation cancels.  Per PDF spec the
    transformed BBox is then re-fitted to /Rect, so only the linear (rotation)
    part matters — translation is left at 0.  None for /Rotate 0.
    """
    if rotate == 90:
        return [0.0, 1.0, -1.0, 0.0, 0.0, 0.0]    # +90° (CCW) cancels CW display
    if rotate == 180:
        return [-1.0, 0.0, 0.0, -1.0, 0.0, 0.0]
    if rotate == 270:
        return [0.0, -1.0, 1.0, 0.0, 0.0, 0.0]    # -90° (CW)
    return None


def _freetext_content(ann_obj, text, bw, bh):
    """Content-stream ops for a FreeText box of bw x bh (origin bottom-left):
    background (/IC), border (/C, /BS /W) and word-wrapped text (/DA).
    Returns (ops, font_name).  Shared by plain text boxes and callouts."""
    import re
    # ── Parse /DA for font name, size, text-colour operators ──────────────
    da = str(ann_obj.get('/DA', '') or '/Helvetica 11 Tf 0 g')
    font_name  = 'Helvetica'
    font_size  = 11.0
    tf_m = re.search(r'/(\S+)\s+([\d.]+)\s+Tf', da)
    if tf_m:
        font_name = tf_m.group(1)
        try: font_size = float(tf_m.group(2))
        except ValueError: pass
    # Everything after "Tf" in /DA is the text-colour operator(s)
    text_color_ops = '0 g'
    after_tf = re.search(r'\bTf\b\s+(.*)', da)
    if after_tf and after_tf.group(1).strip():
        text_color_ops = after_tf.group(1).strip()

    # ── Background fill from /IC ───────────────────────────────────────────
    ops = ['q']
    ic = ann_obj.get('/IC')
    if ic is not None:
        if hasattr(ic, 'get_object'): ic = ic.get_object()
        try:
            rgb = [float(c) for c in ic]
            if len(rgb) >= 3:
                ops.append(f'{rgb[0]:.4f} {rgb[1]:.4f} {rgb[2]:.4f} rg')
                ops.append(f'0 0 {bw:.3f} {bh:.3f} re f')
        except Exception:
            pass

    # ── Border stroke from /C, width from /BS /W (skip when width<=0) ───────
    bs = ann_obj.get('/BS')
    if hasattr(bs, 'get_object'): bs = bs.get_object()
    border_w = 1.0
    if bs is not None:
        try: border_w = float(bs.get('/W', 1.0))
        except Exception: border_w = 1.0
    c_arr = ann_obj.get('/C')
    if c_arr is not None and border_w > 0:
        if hasattr(c_arr, 'get_object'): c_arr = c_arr.get_object()
        try:
            rgb = [float(c) for c in c_arr]
            if len(rgb) >= 3:
                half = border_w / 2.0
                ops += [f'{rgb[0]:.4f} {rgb[1]:.4f} {rgb[2]:.4f} RG',
                        f'{border_w:.3f} w',
                        f'{half:.3f} {half:.3f} {bw-border_w:.3f} '
                        f'{bh-border_w:.3f} re S']
        except Exception:
            pass

    # ── Word-wrap text ─────────────────────────────────────────────────────
    pad  = max(3.0, font_size * 0.35)
    lh   = font_size * 1.35
    cpl  = max(1, int((bw - 2 * pad) / (font_size * 0.55)))  # chars per line
    logger.info("[FREETEXT-GEN] fallback regen: bw=%.2f bh=%.2f pad=%.2f "
                "font=%s size=%.2f chars_per_line=%d text_len=%d",
                bw, bh, pad, font_name, font_size, cpl, len(text))

    def _wrap(para):
        if not para:
            return ['']
        words, lines, cur = para.split(' '), [], ''
        for w in words:
            if not cur:
                cur = w
            elif len(cur) + 1 + len(w) <= cpl:
                cur += ' ' + w
            else:
                lines.append(cur); cur = w
        lines.append(cur)
        return lines

    def _esc(s):
        return (s.replace('\\', '\\\\').replace('(', '\\(')
                 .replace(')', '\\)').replace('\r','').replace('\n',''))

    wrapped = []
    for para in text.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        wrapped.extend(_wrap(para))

    start_y = bh - pad - font_size
    ops += ['BT', f'/{font_name} {font_size:.2f} Tf', text_color_ops,
            f'{pad:.3f} {start_y:.3f} Td', f'{lh:.3f} TL']
    for i, ln in enumerate(wrapped):
        ops.append(f'({_esc(ln)}) Tj' if i == 0 else f'T* ({_esc(ln)}) Tj')
    ops += ['ET', 'Q']

    return ops, font_name


def _generate_freetext_ap(ann_obj, text, rect_vals, writer, layout_wh=None,
                          ap_matrix=None):
    """Build and attach an /AP /N appearance XObject for a FreeText annotation.

    Reads font/size from /DA, background from /IC, border from /C so the
    regenerated appearance matches the annotation's declared style.

    layout_wh/ap_matrix: on a rotated page the text is laid out upright in the
    display-frame box dims (layout_wh) and rotated into raw space by ap_matrix,
    so it renders upright after /Rotate.  Omit both for unrotated pages.
    """
    import re
    from pypdf.generic import (DictionaryObject, NameObject, ArrayObject,
                               FloatObject, DecodedStreamObject)

    rx1, ry1, rx2, ry2 = rect_vals
    if layout_wh:
        bw, bh = layout_wh                       # author upright in display dims
    else:
        bw = rx2 - rx1
        bh = ry2 - ry1
    if bw <= 0 or bh <= 0:
        return

    ops, font_name = _freetext_content(ann_obj, text, bw, bh)

    stream_bytes = '\n'.join(ops).encode('latin-1', errors='replace')

    # ── Build XObject ──────────────────────────────────────────────────────
    xobj = DecodedStreamObject()
    xobj.set_data(stream_bytes)
    xobj[NameObject('/Type')]    = NameObject('/XObject')
    xobj[NameObject('/Subtype')] = NameObject('/Form')
    xobj[NameObject('/BBox')]    = ArrayObject([
        FloatObject(0.0), FloatObject(0.0), FloatObject(bw), FloatObject(bh)])
    if ap_matrix:
        xobj[NameObject('/Matrix')] = ArrayObject([FloatObject(v) for v in ap_matrix])
    font_dict = DictionaryObject({
        NameObject('/Type'):     NameObject('/Font'),
        NameObject('/Subtype'):  NameObject('/Type1'),
        NameObject('/BaseFont'): NameObject(f'/{font_name}'),
    })
    xobj[NameObject('/Resources')] = DictionaryObject({
        NameObject('/Font'): DictionaryObject({
            NameObject(f'/{font_name}'): writer._add_object(font_dict)
        })
    })
    ap_ref  = writer._add_object(xobj)
    ap_dict = DictionaryObject({NameObject('/N'): ap_ref})
    ann_obj[NameObject('/AP')] = writer._add_object(ap_dict)


# ── Callout: a text box with a leader line (v3.5) ───────────────────────────
# Written as the standard FreeText callout (/IT /FreeTextCallout, /CL leader
# points tip -> knee -> end, /LE arrow at the tip, /RD the box inside /Rect),
# so Acrobat reads it as a callout and Acrobat's callouts lift here.  The
# leader is decided from the box and the tip alone (_callout_leader); the
# client mirrors the same rule (_calloutLeader) so the preview is the result.
_CALLOUT_KNEE_PT = 12.0


def _callout_leader(box, tip):
    """Display-frame box [x1,y1,x2,y2] (PDF y-up) and tip (x,y) -> (end, knee).
    The leader leaves the middle of the box side facing the tip: left/right
    when the tip is beside the box, else top/bottom; the knee stands
    _CALLOUT_KNEE_PT out from that side, so the last stretch is square to it."""
    x1, y1, x2, y2 = box
    tx, ty = tip
    xm, ym = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    k = _CALLOUT_KNEE_PT
    if tx < x1:
        return (x1, ym), (x1 - k, ym)
    if tx > x2:
        return (x2, ym), (x2 + k, ym)
    if ty > y2:
        return (xm, y2), (xm, y2 + k)
    return (xm, y1), (xm, y1 - k)


def _callout_arrow_ops(tip, knee, head):
    """Open arrowhead at *tip*, pointing away from *knee* (two strokes)."""
    tx, ty = tip
    ang = math.atan2(ty - knee[1], tx - knee[0])
    spread = math.radians(28)
    out = []
    for sgn in (1, -1):
        hx = tx - head * math.cos(ang + sgn * spread)
        hy = ty - head * math.sin(ang + sgn * spread)
        out.append(f'{tx:.3f} {ty:.3f} m {hx:.3f} {hy:.3f} l S')
    return out


def _generate_callout_ap(ann_obj, text, box_d, tip_d, writer, rotate=0):
    """Attach a callout appearance and return the DISPLAY-frame union box
    [x1,y1,x2,y2] it covers (box + leader + arrowhead).

    Everything is authored upright in display coordinates relative to that
    union box; on a rotated page the form's /Matrix counter-rotates it (the
    same mechanism as a rotated text box), so the PDF spec's BBox->Rect fit
    lands it exactly on the raw /Rect the caller derives from the union."""
    from pypdf.generic import (DictionaryObject, NameObject, ArrayObject,
                               FloatObject, DecodedStreamObject)
    bx1, by1, bx2, by2 = box_d
    bw, bh = bx2 - bx1, by2 - by1
    end, knee = _callout_leader(box_d, tip_d)

    bs = ann_obj.get('/BS')
    if hasattr(bs, 'get_object'): bs = bs.get_object()
    try:    lw = float(bs.get('/W', 1.0)) if bs is not None else 1.0
    except Exception: lw = 1.0
    lw = max(0.5, lw)                       # the leader is always drawn
    col = _read_color_arr(ann_obj.get('/C')) or [1.0, 0.0, 0.0]
    head = max(6.0, lw * 4.0)
    pad = head + lw
    ux1 = min(bx1, tip_d[0], knee[0]) - pad
    uy1 = min(by1, tip_d[1], knee[1]) - pad
    ux2 = max(bx2, tip_d[0], knee[0]) + pad
    uy2 = max(by2, tip_d[1], knee[1]) + pad
    uw, uh = ux2 - ux1, uy2 - uy1

    box_ops, font_name = _freetext_content(ann_obj, text, bw, bh)
    sh = lambda p: (p[0] - ux1, p[1] - uy1)        # union-local coords
    t, k, e = sh(tip_d), sh(knee), sh(end)
    ops = ['q', f'1 0 0 1 {bx1 - ux1:.3f} {by1 - uy1:.3f} cm'] + box_ops + ['Q',
           'q', f'{col[0]:.4f} {col[1]:.4f} {col[2]:.4f} RG', f'{lw:.3f} w',
           '1 J 1 j',
           f'{t[0]:.3f} {t[1]:.3f} m {k[0]:.3f} {k[1]:.3f} l {e[0]:.3f} {e[1]:.3f} l S']
    ops += _callout_arrow_ops(t, k, head) + ['Q']

    xobj = DecodedStreamObject()
    xobj.set_data('\n'.join(ops).encode('latin-1', errors='replace'))
    xobj[NameObject('/Type')]    = NameObject('/XObject')
    xobj[NameObject('/Subtype')] = NameObject('/Form')
    xobj[NameObject('/BBox')]    = ArrayObject([FloatObject(0.0), FloatObject(0.0),
                                                FloatObject(uw), FloatObject(uh)])
    m = _ap_upright_matrix(rotate) if rotate else None
    if m:
        xobj[NameObject('/Matrix')] = ArrayObject([FloatObject(v) for v in m])
    font_dict = DictionaryObject({
        NameObject('/Type'):     NameObject('/Font'),
        NameObject('/Subtype'):  NameObject('/Type1'),
        NameObject('/BaseFont'): NameObject(f'/{font_name}'),
    })
    xobj[NameObject('/Resources')] = DictionaryObject({
        NameObject('/Font'): DictionaryObject({
            NameObject(f'/{font_name}'): writer._add_object(font_dict)})})
    ann_obj[NameObject('/AP')] = writer._add_object(
        DictionaryObject({NameObject('/N'): writer._add_object(xobj)}))
    return [ux1, uy1, ux2, uy2], (end, knee)


def _callout_geometry_raw(ann):
    """(inner box [x1,y1,x2,y2], tip (x,y)) of a callout, in RAW user space:
    the box is /Rect inset by /RD (the standard way a callout says where its
    text box sits inside the bigger /Rect); the tip is the first /CL point."""
    def _arr(key):
        v = ann.get(key)
        if hasattr(v, 'get_object'): v = v.get_object()
        try:
            return [float(x) for x in (v or [])]
        except Exception:
            return []
    r = _arr('/Rect')
    if len(r) < 4:
        return None, None
    x1, x2 = min(r[0], r[2]), max(r[0], r[2])
    y1, y2 = min(r[1], r[3]), max(r[1], r[3])
    rd = _arr('/RD')
    if len(rd) >= 4:
        x1, y1, x2, y2 = x1 + rd[0], y1 + rd[1], x2 - rd[2], y2 - rd[3]
    cl = _arr('/CL')
    tip = (cl[0], cl[1]) if len(cl) >= 4 else None
    return [x1, y1, x2, y2], tip


# ── Review stamps: APPROVED, REJECTED, ... (v3.5) ───────────────────────────
# A /Stamp with a VECTOR appearance (rounded frame, the label in Helvetica-Bold
# fitted to the box, an optional second line with name and date), marked
# /PWKind /RubberStamp and carrying its text in /PWStampLabel / /PWStampSub so
# it lifts back as an editable stamp.  The image and signature tools also write
# /Stamp, but those are page CONTENT (never listed); a review stamp is review
# markup, so it is listed under Comments.  /Name is set to the standard name
# where one exists, so other viewers know what kind of stamp it is.
_STAMP_STD_NAMES = {
    'approved': '/Approved', 'rejected': '/NotApproved', 'draft': '/Draft',
    'confidential': '/Confidential', 'for_information': '/ForComment',
    'final': '/Final',
}
_STAMP_LABEL_MAX, _STAMP_SUB_MAX = 60, 120

# Helvetica-Bold advance widths (Adobe AFM, per 1000 em) for the label.
_HELVETICA_BOLD_W = dict(zip(
    'ABCDEFGHIJKLMNOPQRSTUVWXYZ',
    (722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722,
     778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611)))
_HELVETICA_BOLD_W.update(dict(zip(
    'abcdefghijklmnopqrstuvwxyz',
    (556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611,
     611, 611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500))))
_HELVETICA_BOLD_W.update({' ': 278, '-': 333, '.': 278, ',': 278, ':': 333,
                          '/': 278, '&': 722, "'": 238, '!': 333, '?': 611})
_HELVETICA_BOLD_W.update({str(d): 556 for d in range(10)})


def _base_char(ch):
    """'É' -> 'E': accented Latin letters take their base letter's width."""
    import unicodedata
    d = unicodedata.normalize('NFD', ch)
    return d[0] if d else ch


def _text_width(text, size, bold=False):
    table = _HELVETICA_BOLD_W if bold else _HELVETICA_W
    return sum(table.get(c, table.get(_base_char(c), 600)) for c in text) / 1000.0 * size


def _winansi_literal(text):
    """A PDF string literal for a WinAnsi (cp1252) base-14 font: escaped, and
    any character cp1252 cannot hold shown as '?'."""
    b = text.encode('cp1252', errors='replace')
    out = []
    for byte in b:
        c = chr(byte)
        if c in '\\()':
            out.append('\\' + c)
        elif byte < 32 or byte > 126:
            out.append('\\%03o' % byte)
        else:
            out.append(c)
    return '(' + ''.join(out) + ')'


def _review_stamp_ops(label, sub, color, bw, bh):
    """Content ops for a review stamp in a bw x bh box (origin bottom-left)."""
    c = color
    lw = max(1.2, min(4.0, bh * 0.05))
    r = min(bh * 0.18, bw * 0.1, 10.0)
    h = lw / 2.0
    x1, y1, x2, y2 = h, h, bw - h, bh - h
    k = 0.5523 * r                                   # Bezier circle constant
    ops = [f'{c[0]:.4f} {c[1]:.4f} {c[2]:.4f} RG {c[0]:.4f} {c[1]:.4f} {c[2]:.4f} rg',
           f'{lw:.3f} w',
           f'{x1 + r:.3f} {y1:.3f} m {x2 - r:.3f} {y1:.3f} l',
           f'{x2 - r + k:.3f} {y1:.3f} {x2:.3f} {y1 + r - k:.3f} {x2:.3f} {y1 + r:.3f} c',
           f'{x2:.3f} {y2 - r:.3f} l',
           f'{x2:.3f} {y2 - r + k:.3f} {x2 - r + k:.3f} {y2:.3f} {x2 - r:.3f} {y2:.3f} c',
           f'{x1 + r:.3f} {y2:.3f} l',
           f'{x1 + r - k:.3f} {y2:.3f} {x1:.3f} {y2 - r + k:.3f} {x1:.3f} {y2 - r:.3f} c',
           f'{x1:.3f} {y1 + r:.3f} l',
           f'{x1:.3f} {y1 + r - k:.3f} {x1 + r - k:.3f} {y1:.3f} {x1 + r:.3f} {y1:.3f} c',
           'h S']
    pad = lw + max(4.0, bh * 0.14)
    avail = max(1.0, bw - 2 * pad)
    w1 = _text_width(label, 1.0, bold=True) or 1.0
    s1 = min(bh * (0.46 if sub else 0.6), avail / w1)
    s2 = 0.0
    if sub:
        w2 = _text_width(sub, 1.0) or 1.0
        s2 = min(bh * 0.2, s1 * 0.55, avail / w2)
    gap = s1 * 0.3 if sub else 0.0
    # Cap height ~0.72 em; centre the block (label + gap + sub) vertically.
    block = s1 * 0.72 + (gap + s2 * 0.72 if sub else 0.0)
    base1 = (bh + block) / 2.0 - s1 * 0.72
    ops += ['BT', f'/HelvB {s1:.3f} Tf',
            f'{(bw - w1 * s1) / 2.0:.3f} {base1:.3f} Td',
            f'{_winansi_literal(label)} Tj', 'ET']
    if sub:
        base2 = base1 - gap - s2 * 0.72
        ops += ['BT', f'/Helv {s2:.3f} Tf',
                f'{(bw - _text_width(sub, s2)) / 2.0:.3f} {base2:.3f} Td',
                f'{_winansi_literal(sub)} Tj', 'ET']
    return ops


def _generate_review_stamp_ap(ann_obj, label, sub, color, bw, bh, writer,
                              ap_matrix=None):
    """Attach the vector appearance.  On a rotated page bw/bh are the DISPLAY
    dims and ap_matrix counter-rotates (as for image stamps)."""
    from pypdf.generic import (DictionaryObject, NameObject, ArrayObject,
                               FloatObject, DecodedStreamObject)
    ops = ['q'] + _review_stamp_ops(label, sub, color, bw, bh) + ['Q']
    xobj = DecodedStreamObject()
    xobj.set_data('\n'.join(ops).encode('latin-1', errors='replace'))
    xobj[NameObject('/Type')]    = NameObject('/XObject')
    xobj[NameObject('/Subtype')] = NameObject('/Form')
    xobj[NameObject('/BBox')]    = ArrayObject([FloatObject(0.0), FloatObject(0.0),
                                                FloatObject(bw), FloatObject(bh)])
    if ap_matrix:
        xobj[NameObject('/Matrix')] = ArrayObject([FloatObject(v) for v in ap_matrix])

    def _font(base):
        return writer._add_object(DictionaryObject({
            NameObject('/Type'): NameObject('/Font'),
            NameObject('/Subtype'): NameObject('/Type1'),
            NameObject('/BaseFont'): NameObject(base),
            NameObject('/Encoding'): NameObject('/WinAnsiEncoding')}))
    xobj[NameObject('/Resources')] = DictionaryObject({
        NameObject('/Font'): DictionaryObject({
            NameObject('/HelvB'): _font('/Helvetica-Bold'),
            NameObject('/Helv'):  _font('/Helvetica')})})
    ann_obj[NameObject('/AP')] = writer._add_object(
        DictionaryObject({NameObject('/N'): writer._add_object(xobj)}))


def _is_review_stamp(ann):
    return (str(ann.get('/Subtype', '')) == '/Stamp'
            and str(ann.get('/PWKind', '')) == '/RubberStamp')


def _listed_stamp(ann):
    """A /Stamp that is review markup: ours, or another producer's named stamp
    (Acrobat's APPROVED etc.).  Image and signature stamps carry no /Name."""
    return (str(ann.get('/Subtype', '')) == '/Stamp'
            and (_is_review_stamp(ann) or ann.get('/Name') is not None))


def _make_image_xobject(writer, img_bytes):
    """Embed raw image bytes as a PDF image XObject (handling alpha via SMask).
    Returns (img_ref, width, height) or (None, 0, 0) on failure.  Mirrors the
    editor's image-embed logic so viewer image stamps match its output."""
    import io as _io, zlib as _zlib
    from PIL import Image as _PILImage
    from pypdf.generic import (NameObject, NumberObject,
                               DecodedStreamObject, EncodedStreamObject)
    try:
        src  = _PILImage.open(_io.BytesIO(img_bytes))
        mode = src.mode
        has_alpha = mode in ('RGBA', 'LA') or (mode == 'P' and 'transparency' in src.info)
        if has_alpha:
            rgba = _PILImage.open(_io.BytesIO(img_bytes)).convert('RGBA')
            rgb  = rgba.convert('RGB')
            a    = rgba.split()[3]
            smask = EncodedStreamObject()
            smask._data = _zlib.compress(a.tobytes(), 6)
            smask.update({
                NameObject('/Type'):            NameObject('/XObject'),
                NameObject('/Subtype'):         NameObject('/Image'),
                NameObject('/Width'):           NumberObject(rgba.width),
                NameObject('/Height'):          NumberObject(rgba.height),
                NameObject('/ColorSpace'):      NameObject('/DeviceGray'),
                NameObject('/BitsPerComponent'): NumberObject(8),
                NameObject('/Filter'):          NameObject('/FlateDecode'),
            })
            img = EncodedStreamObject()
            img._data = _zlib.compress(rgb.tobytes(), 6)
            img.update({
                NameObject('/Type'):            NameObject('/XObject'),
                NameObject('/Subtype'):         NameObject('/Image'),
                NameObject('/Width'):           NumberObject(rgba.width),
                NameObject('/Height'):          NumberObject(rgba.height),
                NameObject('/ColorSpace'):      NameObject('/DeviceRGB'),
                NameObject('/BitsPerComponent'): NumberObject(8),
                NameObject('/Filter'):          NameObject('/FlateDecode'),
                NameObject('/SMask'):           writer._add_object(smask),
            })
            return writer._add_object(img), rgba.width, rgba.height
        rgb = _PILImage.open(_io.BytesIO(img_bytes)).convert('RGB')
        buf = _io.BytesIO(); rgb.save(buf, format='JPEG', quality=92)
        img = DecodedStreamObject()
        img._data = buf.getvalue()
        img.update({
            NameObject('/Type'):            NameObject('/XObject'),
            NameObject('/Subtype'):         NameObject('/Image'),
            NameObject('/Width'):           NumberObject(rgb.width),
            NameObject('/Height'):          NumberObject(rgb.height),
            NameObject('/ColorSpace'):      NameObject('/DeviceRGB'),
            NameObject('/BitsPerComponent'): NumberObject(8),
            NameObject('/Filter'):          NameObject('/DCTDecode'),
        })
        return writer._add_object(img), rgb.width, rgb.height
    except Exception as e:
        logger.warning(f"[IMG] embed failed: {e}")
        return None, 0, 0


def _stamp_image_data_url(ann):
    """Extract a /Stamp annotation's embedded image back to a data URL so it can
    be lifted for re-editing.  Returns 'data:image/...;base64,...' or None."""
    import io as _io
    try:
        ap = ann.get('/AP')
        if hasattr(ap, 'get_object'): ap = ap.get_object()
        n = ap.get('/N') if ap is not None else None
        if hasattr(n, 'get_object'): n = n.get_object()
        res = n.get('/Resources') if n is not None else None
        if hasattr(res, 'get_object'): res = res.get_object()
        xo = res.get('/XObject') if res is not None else None
        if hasattr(xo, 'get_object'): xo = xo.get_object()
        if not xo:
            return None
        img = None
        for k in list(xo.keys()):
            cand = xo[k]
            if hasattr(cand, 'get_object'): cand = cand.get_object()
            if str(cand.get('/Subtype')) == '/Image':
                img = cand; break
        if img is None:
            return None
        filt = img.get('/Filter')
        if hasattr(filt, 'get_object'): filt = filt.get_object()
        filt = str(filt)
        w, h = int(img.get('/Width')), int(img.get('/Height'))
        if 'DCTDecode' in filt:
            return ('data:image/jpeg;base64,'
                    + base64.b64encode(img.get_data()).decode('ascii'))
        # FlateDecode RGB (+ optional grayscale SMask alpha) → rebuild a PNG.
        from PIL import Image as _PILImage
        pil = _PILImage.frombytes('RGB', (w, h), img.get_data())
        sm = img.get('/SMask')
        if sm is not None:
            if hasattr(sm, 'get_object'): sm = sm.get_object()
            a = _PILImage.frombytes('L', (int(sm.get('/Width')), int(sm.get('/Height'))),
                                    sm.get_data())
            pil = pil.convert('RGBA'); pil.putalpha(a)
        buf = _io.BytesIO(); pil.save(buf, format='PNG')
        return 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')
    except Exception as e:
        logger.warning(f"[IMG] stamp extract failed: {e}")
        return None


def _cloud_path_ops(bx1, by1, bx2, by2, arc):
    """Return content-stream ops drawing a revision-cloud (bumpy) closed path
    around the rectangle (bx1,by1)-(bx2,by2).  Bumps bulge outward.

    Mirrors the editor's cloud algorithm (gentle cubic-Bézier bumps).
    """
    import math
    cx_mid, cy_mid = (bx1 + bx2) / 2.0, (by1 + by2) / 2.0

    segs = []                     # ('h'|'v', sx, sy, ex, ey) around the perimeter
    x = bx1
    while x < bx2:
        segs.append(('h', x, by2, min(x + arc * 2, bx2), by2)); x += arc * 2
    y = by2
    while y > by1:
        segs.append(('v', bx2, y, bx2, max(y - arc * 2, by1))); y -= arc * 2
    x = bx2
    while x > bx1:
        segs.append(('h', x, by1, max(x - arc * 2, bx1), by1)); x -= arc * 2
    y = by1
    while y < by2:
        segs.append(('v', bx1, y, bx1, min(y + arc * 2, by2))); y += arc * 2

    if not segs:
        return [f'{bx1:.3f} {by1:.3f} {bx2-bx1:.3f} {by2-by1:.3f} re']

    out = [f'{segs[0][1]:.3f} {segs[0][2]:.3f} m']
    for kind, sx, sy, ex, ey in segs:
        mx, my = (sx + ex) / 2.0, (sy + ey) / 2.0
        r = math.hypot(ex - sx, ey - sy) / 2.0
        if r < 0.5:
            out.append(f'{ex:.3f} {ey:.3f} l'); continue
        if kind == 'h':
            nx, ny = 0.0, (1.0 if my > cy_mid else -1.0)
        else:
            nx, ny = (1.0 if mx > cx_mid else -1.0), 0.0
        dl = math.hypot(ex - sx, ey - sy) or 1.0
        tx, ty = (ex - sx) / dl, (ey - sy) / dl
        bulge, tang = r * 0.75, r * 0.5
        cp1x, cp1y = sx + tx * tang + nx * bulge, sy + ty * tang + ny * bulge
        cp2x, cp2y = ex - tx * tang + nx * bulge, ey - ty * tang + ny * bulge
        out.append(f'{cp1x:.3f} {cp1y:.3f} {cp2x:.3f} {cp2y:.3f} {ex:.3f} {ey:.3f} c')
    out.append('h')
    return out


def _generate_highlight_ap(ann_obj, rect, color, writer):
    """Build a /Highlight appearance: translucent (Multiply) colour fill so the
    underlying text shows through, like a real highlighter."""
    from pypdf.generic import (DictionaryObject, NameObject, ArrayObject,
                               FloatObject, DecodedStreamObject)
    rx1, ry1, rx2, ry2 = rect
    W, H = rx2 - rx1, ry2 - ry1
    c = color or [1.0, 0.92, 0.0]
    stream = (f'q /GSmul gs {c[0]:.4f} {c[1]:.4f} {c[2]:.4f} rg '
              f'0 0 {W:.3f} {H:.3f} re f Q').encode('latin-1', 'replace')
    xobj = DecodedStreamObject(); xobj.set_data(stream)
    xobj[NameObject('/Type')]    = NameObject('/XObject')
    xobj[NameObject('/Subtype')] = NameObject('/Form')
    xobj[NameObject('/BBox')]    = ArrayObject([FloatObject(0), FloatObject(0),
                                                FloatObject(W), FloatObject(H)])
    xobj[NameObject('/Matrix')]  = ArrayObject([FloatObject(1), FloatObject(0),
        FloatObject(0), FloatObject(1), FloatObject(rx1), FloatObject(ry1)])
    gs = DictionaryObject({NameObject('/Type'): NameObject('/ExtGState'),
                           NameObject('/BM'): NameObject('/Multiply')})
    xobj[NameObject('/Resources')] = DictionaryObject({
        NameObject('/ExtGState'): DictionaryObject({
            NameObject('/GSmul'): writer._add_object(gs)})})
    ap_ref = writer._add_object(xobj)
    ann_obj[NameObject('/AP')] = writer._add_object(
        DictionaryObject({NameObject('/N'): ap_ref}))


# ── Text markup on selected text (v3.5) ──────────────────────────────────────
# Highlight / Underline / StrikeOut / Squiggly written from a TEXT SELECTION:
# one quad per selected line (/QuadPoints, the PDF-standard shape Acrobat writes
# and reads), not one box.  Marked /PWKind /TextMarkup so the viewer selects
# them as text markup (recolour, change type, delete) instead of lifting them
# into a movable box — moving a highlight off its words makes no sense.  The box
# Highlight tool (no quads) is unchanged and still lifts as a box; it is what a
# scanned page with no text needs.
_TEXT_MARKUP = ('Highlight', 'Underline', 'StrikeOut', 'Squiggly')
_TEXT_MARKUP_DEFAULT_RGB = {
    'Highlight': [1.0, 0.92, 0.0], 'Underline': [0.0, 0.45, 0.85],
    'StrikeOut': [0.86, 0.1, 0.1], 'Squiggly':  [0.86, 0.1, 0.1],
}
_TEXT_MARKUP_MAX_QUADS = 2000


def _quads_from_annot(ann):
    """An annotation's /QuadPoints as [[x1,y1,...,x4,y4], ...] (TL, TR, BL, BR
    per the spec).  Falls back to the /Rect as one quad."""
    qp = ann.get('/QuadPoints')
    if hasattr(qp, 'get_object'):
        qp = qp.get_object()
    out = []
    try:
        vals = [float(v) for v in (qp or [])]
        for i in range(0, len(vals) - 7, 8):
            out.append(vals[i:i + 8])
    except Exception:
        out = []
    if not out:
        r = ann.get('/Rect')
        if hasattr(r, 'get_object'):
            r = r.get_object()
        try:
            x1, y1, x2, y2 = [float(v) for v in r][:4]
            x1, x2 = min(x1, x2), max(x1, x2)
            y1, y2 = min(y1, y2), max(y1, y2)
            out = [[x1, y2, x2, y2, x1, y1, x2, y1]]
        except Exception:
            out = []
    return out


def _is_text_markup(ann):
    """True for markup that is edited as TEXT markup rather than lifted as a
    box: underline/strikeout/squiggly always; a highlight when we wrote it from
    a text selection, or when it spans several quads (a foreign multi-line
    highlight would lose its shape as a box)."""
    sub = str(ann.get('/Subtype', ''))
    if sub in ('/Underline', '/StrikeOut', '/Squiggly'):
        return True
    if sub == '/Highlight':
        return (str(ann.get('/PWKind', '')) == '/TextMarkup'
                or len(_quads_from_annot(ann)) > 1)
    return False


def _quad_frame(q):
    """(BL, along, up, length, height) for a quad: BL corner, unit vector along
    the text, unit vector toward its top, and the quad's extent each way.
    Works for any orientation, so a rotated page needs nothing special."""
    tlx, tly, trx, try_, blx, bly, brx, bry = q
    ax, ay = brx - blx, bry - bly
    ux, uy = tlx - blx, tly - bly
    L = math.hypot(ax, ay) or 1.0
    H = math.hypot(ux, uy) or 1.0
    return (blx, bly), (ax / L, ay / L), (ux / H, uy / H), L, H


def _text_markup_ap_ops(kind, quads, color):
    """Content-stream ops (absolute page coords) drawing *kind* over *quads*.
    Returns (ops, pad) — pad is how far a stroke can reach past the quads."""
    c = color or _TEXT_MARKUP_DEFAULT_RGB.get(kind, [1.0, 0.92, 0.0])
    ops, pad = [], 0.0
    if kind == 'Highlight':
        ops.append(f'/GSmul gs {c[0]:.4f} {c[1]:.4f} {c[2]:.4f} rg')
        for q in quads:
            tlx, tly, trx, try_, blx, bly, brx, bry = q
            ops.append(f'{tlx:.3f} {tly:.3f} m {trx:.3f} {try_:.3f} l '
                       f'{brx:.3f} {bry:.3f} l {blx:.3f} {bly:.3f} l h f')
        return ops, 0.0
    ops.append(f'{c[0]:.4f} {c[1]:.4f} {c[2]:.4f} RG 1 J 1 j')
    for q in quads:
        (bx, by), (ax, ay), (ux, uy), L, H = _quad_frame(q)
        w = max(0.5, H / 14.0)
        pad = max(pad, w + H / 8.0)
        if kind == 'Squiggly':
            amp, step = max(0.6, H / 14.0), max(1.5, H / 6.0)
            base = w + amp
            pts, t, up = [], 0.0, False
            while t <= L + 1e-6:
                off = base + (amp if up else -amp)
                pts.append((bx + ax * t + ux * off, by + ay * t + uy * off))
                t += step
                up = not up
            if len(pts) < 2:
                pts = [(bx + ux * base, by + uy * base),
                       (bx + ax * L + ux * base, by + ay * L + uy * base)]
            seg = ' '.join(f'{x:.3f} {y:.3f} l' for x, y in pts[1:])
            ops.append(f'{w * 0.8:.3f} w {pts[0][0]:.3f} {pts[0][1]:.3f} m {seg} S')
            continue
        # Underline sits just above the quad's bottom (the char boxes include
        # descenders); strikeout through the middle of the x-height band.
        off = w if kind == 'Underline' else H * 0.45
        x1, y1 = bx + ux * off, by + uy * off
        x2, y2 = x1 + ax * L, y1 + ay * L
        ops.append(f'{w:.3f} w {x1:.3f} {y1:.3f} m {x2:.3f} {y2:.3f} l S')
    return ops, pad


def _generate_text_markup_ap(ann_obj, kind, quads, color, writer):
    """Attach an /AP to a text-markup annotation and return its /Rect.  The
    appearance is drawn in absolute page coordinates with BBox == Rect, so the
    form maps onto the page with no transform (pdfium renders the AP; Acrobat
    uses it too when present)."""
    from pypdf.generic import (DictionaryObject, NameObject, ArrayObject,
                               FloatObject, DecodedStreamObject)
    ops, pad = _text_markup_ap_ops(kind, quads, color)
    xs = [q[i] for q in quads for i in (0, 2, 4, 6)]
    ys = [q[i] for q in quads for i in (1, 3, 5, 7)]
    bbox = [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad]
    stream = ('q ' + '\n'.join(ops) + ' Q').encode('latin-1', 'replace')
    xobj = DecodedStreamObject(); xobj.set_data(stream)
    xobj[NameObject('/Type')]    = NameObject('/XObject')
    xobj[NameObject('/Subtype')] = NameObject('/Form')
    xobj[NameObject('/BBox')]    = ArrayObject([FloatObject(v) for v in bbox])
    if kind == 'Highlight':
        gs = DictionaryObject({NameObject('/Type'): NameObject('/ExtGState'),
                               NameObject('/BM'): NameObject('/Multiply')})
        xobj[NameObject('/Resources')] = DictionaryObject({
            NameObject('/ExtGState'): DictionaryObject({
                NameObject('/GSmul'): writer._add_object(gs)})})
    ann_obj[NameObject('/AP')] = writer._add_object(
        DictionaryObject({NameObject('/N'): writer._add_object(xobj)}))
    return bbox


def _display_quads_to_raw(rects, rotate, raw_W, raw_H, off_x, off_y):
    """Display-frame line boxes [[x1,y1,x2,y2], ...] (PDF y-up) → raw quads
    [TL, TR, BL, BR] (8 floats each).  The four corners are transformed as
    POINTS, so on a rotated page each quad keeps the text's own orientation
    (its 'bottom' edge is still under the words) — which is what underline and
    strikeout are drawn from."""
    out = []
    for r in rects[:_TEXT_MARKUP_MAX_QUADS]:
        try:
            x1, y1, x2, y2 = [float(v) for v in r][:4]
        except Exception:
            continue
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
            continue
        x1, x2 = min(x1, x2), max(x1, x2)
        y1, y2 = min(y1, y2), max(y1, y2)
        if x2 - x1 <= 0 or y2 - y1 <= 0:
            continue
        pts = [x1, y2, x2, y2, x1, y1, x2, y1]
        if rotate or off_x or off_y:
            pts = _xform_pdf_points(pts, _display_rect_to_raw,
                                    rotate, raw_W, raw_H, off_x, off_y)
        out.append([float(v) for v in pts])
    return out


def _raw_quads_to_display(quads, rotate, raw_W, raw_H, off_x, off_y):
    """Raw quads → display-frame line boxes [x1,y1,x2,y2] (PDF y-up), for the
    viewer's hit-areas and selection ring."""
    out = []
    for q in quads:
        pts = q
        if rotate or off_x or off_y:
            pts = _xform_pdf_points(list(q), _raw_rect_to_display,
                                    rotate, raw_W, raw_H, off_x, off_y)
        xs, ys = pts[0::2], pts[1::2]
        out.append([min(xs), min(ys), max(xs), max(ys)])
    return out


# ── Line ends, vertex shapes and ink (v3.5) ─────────────────────────────────
# The Arrow / Dbl Arrow tools became ONE Line tool with a style per end, so
# the six standard PDF line endings are all drawable.  Polygon and PolyLine
# take arbitrary vertices; a cloud is a BORDER STYLE (/IT /PolygonCloud +
# /BE /S /C, as Acrobat writes it) on a rectangle or a polygon.  Ink is the
# Pen.  All of these are written with their appearance in absolute page
# coordinates (BBox == Rect, no /Matrix), like text markup.
_LINE_ENDS = {'none': '/None', 'open': '/OpenArrow', 'closed': '/ClosedArrow',
              'circle': '/Circle', 'square': '/Square', 'slash': '/Slash'}
_LINE_ENDS_BACK = {v: k for k, v in _LINE_ENDS.items()}
_SHAPE_MAX_POINTS = 6000


def _line_end_names(le):
    """/LE (an array of two names; a single name on some producers' polylines)
    -> ['open', 'none'] style keys.  Unknown arrow-ish names read as 'open'."""
    if hasattr(le, 'get_object'):
        le = le.get_object()
    if le is None:
        return ['none', 'none']
    vals = [str(le)] if isinstance(le, str) else [str(v) for v in list(le)][:2]
    while len(vals) < 2:
        vals.insert(0, '/None')
    return [_LINE_ENDS_BACK.get(v, 'open' if 'Arrow' in v else 'none') for v in vals]


def _line_end_ops(kind, tip, frm, size, lw):
    """Ops drawing line-end *kind* at *tip*, the line arriving from *frm*.
    The current stroke colour is used; closed shapes are FILLED with it (the
    caller has set the fill colour to match)."""
    if kind == 'none':
        return []
    tx, ty = tip
    ang = math.atan2(ty - frm[1], tx - frm[0])
    ca, sa = math.cos(ang), math.sin(ang)
    if kind in ('open', 'closed'):
        spread = math.radians(28)
        pts = [(tx - size * math.cos(ang + sg * spread),
                ty - size * math.sin(ang + sg * spread)) for sg in (1, -1)]
        if kind == 'open':
            return [f'{tx:.3f} {ty:.3f} m {x:.3f} {y:.3f} l S' for x, y in pts]
        (ax, ay), (bx, by) = pts
        return [f'{tx:.3f} {ty:.3f} m {ax:.3f} {ay:.3f} l {bx:.3f} {by:.3f} l h B']
    r = size * 0.35
    if kind == 'circle':
        k = 0.5523 * r
        return [f'{tx + r:.3f} {ty:.3f} m',
                f'{tx + r:.3f} {ty + k:.3f} {tx + k:.3f} {ty + r:.3f} {tx:.3f} {ty + r:.3f} c',
                f'{tx - k:.3f} {ty + r:.3f} {tx - r:.3f} {ty + k:.3f} {tx - r:.3f} {ty:.3f} c',
                f'{tx - r:.3f} {ty - k:.3f} {tx - k:.3f} {ty - r:.3f} {tx:.3f} {ty - r:.3f} c',
                f'{tx + k:.3f} {ty - r:.3f} {tx + r:.3f} {ty - k:.3f} {tx + r:.3f} {ty:.3f} c', 'B']
    if kind == 'square':
        corners = [(-r, -r), (r, -r), (r, r), (-r, r)]
        p = [(tx + cx * ca - cy * sa, ty + cx * sa + cy * ca) for cx, cy in corners]
        return [f'{p[0][0]:.3f} {p[0][1]:.3f} m ' + ' '.join(
            f'{x:.3f} {y:.3f} l' for x, y in p[1:]) + ' h B']
    if kind == 'slash':                       # 30 deg off the perpendicular
        a2 = ang + math.radians(60)
        h = size * 0.5
        return [f'{tx - h * math.cos(a2):.3f} {ty - h * math.sin(a2):.3f} m '
                f'{tx + h * math.cos(a2):.3f} {ty + h * math.sin(a2):.3f} l S']
    return []


def _end_size(lw):
    return max(8.0, lw * 3.5)


def _cloud_polygon_ops(pts, arc):
    """A revision cloud along a CLOSED polygon (list of (x,y)); bumps bulge
    OUTWARD whichever way round the vertices go (sign of the shoelace area)."""
    n = len(pts)
    area2 = sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1]
                for i in range(n))
    out_sign = 1.0 if area2 > 0 else -1.0     # CCW: outward is the right normal
    segs = []
    for i in range(n):
        (sx, sy), (ex, ey) = pts[i], pts[(i + 1) % n]
        L = math.hypot(ex - sx, ey - sy)
        if L < 1e-6:
            continue
        k = max(1, int(round(L / (arc * 2))))
        for j in range(k):
            a0, a1 = j / k, (j + 1) / k
            segs.append((sx + (ex - sx) * a0, sy + (ey - sy) * a0,
                         sx + (ex - sx) * a1, sy + (ey - sy) * a1))
    if not segs:
        return []
    out = [f'{segs[0][0]:.3f} {segs[0][1]:.3f} m']
    for sx, sy, ex, ey in segs:
        dl = math.hypot(ex - sx, ey - sy) or 1.0
        tx, ty = (ex - sx) / dl, (ey - sy) / dl
        nx, ny = ty * out_sign, -tx * out_sign
        r = dl / 2.0
        bulge, tang = r * 0.75, r * 0.5
        out.append(f'{sx + tx * tang + nx * bulge:.3f} {sy + ty * tang + ny * bulge:.3f} '
                   f'{ex - tx * tang + nx * bulge:.3f} {ey - ty * tang + ny * bulge:.3f} '
                   f'{ex:.3f} {ey:.3f} c')
    out.append('h')
    return out


def _cloud_arc_for(pts):
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return max(6.0, min(16.0, min(max(xs) - min(xs), max(ys) - min(ys)) / 4.0 or 10.0))


def _attach_abs_ap(ann_obj, ops, rect, writer, ext=None):
    """Attach an appearance drawn in absolute page coords (BBox == Rect)."""
    from pypdf.generic import (DictionaryObject, NameObject, ArrayObject,
                               FloatObject, DecodedStreamObject)
    xobj = DecodedStreamObject()
    xobj.set_data(('q\n' + '\n'.join(ops) + '\nQ').encode('latin-1', 'replace'))
    xobj[NameObject('/Type')] = NameObject('/XObject')
    xobj[NameObject('/Subtype')] = NameObject('/Form')
    xobj[NameObject('/BBox')] = ArrayObject([FloatObject(v) for v in rect])
    if ext:
        gs = DictionaryObject({NameObject('/Type'): NameObject('/ExtGState')})
        for k, v in ext.items():
            gs[NameObject(k)] = v
        xobj[NameObject('/Resources')] = DictionaryObject({
            NameObject('/ExtGState'): DictionaryObject({
                NameObject('/GS0'): writer._add_object(gs)})})
    ann_obj[NameObject('/AP')] = writer._add_object(
        DictionaryObject({NameObject('/N'): writer._add_object(xobj)}))


def _generate_vertex_shape_ap(ann_obj, closed, pts, style, writer):
    """Polygon (closed) / PolyLine (open) appearance.  Returns the /Rect."""
    lw = max(0.0, float(style.get('border_width', 1.0) or 0.0))
    bc = style.get('border_color') or [1.0, 0.0, 0.0]
    fc = style.get('fill_color') if closed else None
    cloud = bool(style.get('cloud')) and closed
    dashes = None if cloud else (style.get('dashes') or None)
    ends = style.get('line_ends') or ['none', 'none']
    arc = _cloud_arc_for(pts) if cloud else 0.0
    es = _end_size(lw) if (not closed and any(e != 'none' for e in ends)) else 0.0
    pad = lw / 2.0 + 1.0 + arc + es
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    rect = [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad]
    c = bc
    ops = [f'{c[0]:.4f} {c[1]:.4f} {c[2]:.4f} RG', f'{max(lw, 0.5):.3f} w', '1 J 1 j']
    if fc:
        ops.append(f'{fc[0]:.4f} {fc[1]:.4f} {fc[2]:.4f} rg')
    if dashes:
        ops.append('[' + ' '.join(f'{v:.3f}' for v in dashes) + '] 0 d')
    if cloud:
        ops += _cloud_polygon_ops(pts, arc) + ['S']
    else:
        path = f'{pts[0][0]:.3f} {pts[0][1]:.3f} m ' + ' '.join(
            f'{x:.3f} {y:.3f} l' for x, y in pts[1:])
        if closed:
            ops.append(path + ' h ' + ('B' if (fc and lw > 0) else 'f' if fc else 'S'))
        else:
            ops.append(path + ' S')
    if not closed and len(pts) >= 2 and es:
        if dashes:
            ops.append('[] 0 d')
        ops.append(f'{c[0]:.4f} {c[1]:.4f} {c[2]:.4f} rg')
        ops += _line_end_ops(ends[0], pts[0], pts[1], es, lw)
        ops += _line_end_ops(ends[1], pts[-1], pts[-2], es, lw)
    _attach_abs_ap(ann_obj, ops, rect, writer)
    return rect


def _generate_ink_ap(ann_obj, strokes, color, lw, highlighter, writer):
    """Pen appearance: each stroke a round-capped polyline.  The highlighter is
    wide, translucent and multiplied, so text under it stays readable."""
    from pypdf.generic import NameObject, FloatObject
    xs = [x for st in strokes for x in st[0::2]]
    ys = [y for st in strokes for y in st[1::2]]
    pad = lw / 2.0 + 1.0
    rect = [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad]
    ops = []
    if highlighter:
        ops.append('/GS0 gs')
    ops += [f'{color[0]:.4f} {color[1]:.4f} {color[2]:.4f} RG', f'{lw:.3f} w', '1 J 1 j']
    for st in strokes:
        pts = list(zip(st[0::2], st[1::2]))
        if len(pts) == 1:
            pts = pts + [(pts[0][0] + 0.01, pts[0][1])]   # a dot
        ops.append(f'{pts[0][0]:.3f} {pts[0][1]:.3f} m ' + ' '.join(
            f'{x:.3f} {y:.3f} l' for x, y in pts[1:]) + ' S')
    ext = ({'/CA': FloatObject(0.35), '/BM': NameObject('/Multiply')}
           if highlighter else None)
    _attach_abs_ap(ann_obj, ops, rect, writer, ext)
    return rect


def _clean_points(flat, limit):
    """Validate a flat [x,y,x,y,...] list: finite numbers, even length, capped."""
    try:
        v = [float(a) for a in (flat or [])][:limit * 2]
    except Exception:
        return []
    if len(v) % 2:
        v = v[:-1]
    return v if all(math.isfinite(a) for a in v) else []


def _generate_shape_ap(ann_obj, subtype, geom, style, writer):
    """Build and attach an /AP /N appearance for a shape annotation.

    subtype : 'Square' | 'Circle' | 'Polygon' (revision cloud) | 'Line'
    geom    : for Square/Circle/Polygon → /Rect-style [x1,y1,x2,y2] (page coords);
              for Line                  → [x1,y1,x2,y2] endpoints (page coords).
    style   : {'border_color':[r,g,b]|None, 'fill_color':[r,g,b]|None,
               'border_width':float, 'arrow':bool (head at the 2nd endpoint),
               'arrow_start':bool (head at the 1st endpoint — set with 'arrow'
               for a double-ended arrow),
               'dashes':[on,off]|None (dash pattern in points; None = solid)}
    Returns (bbox_rect) — the /Rect to assign to the annotation.
    """
    from pypdf.generic import (DictionaryObject, NameObject, ArrayObject,
                               FloatObject, DecodedStreamObject)
    import math

    bw_pt  = max(0.0, float(style.get('border_width', 1.0) or 0.0))
    bc     = style.get('border_color')
    fc     = style.get('fill_color')
    dashes = style.get('dashes') or None

    def _rg(c, stroke):           # colour-setting operator
        op = 'RG' if stroke else 'rg'
        return f'{c[0]:.4f} {c[1]:.4f} {c[2]:.4f} {op}'

    def _dash_op():               # dash-pattern operator (phase 0)
        return '[' + ' '.join(f'{v:.3f}' for v in dashes) + '] 0 d'

    ops = ['q']

    if subtype in ('Square', 'Circle', 'Polygon'):
        x1, y1, x2, y2 = [float(v) for v in geom]
        rx1, ry1 = min(x1, x2), min(y1, y2)
        rx2, ry2 = max(x1, x2), max(y1, y2)
        # Revision clouds bulge outward — pad by an arc radius so bumps aren't clipped.
        arc  = max(6.0, min(16.0, min(rx2 - rx1, ry2 - ry1) / 4.0)) if rx2 > rx1 and ry2 > ry1 else 10.0
        pad  = bw_pt / 2.0 + 1.0 + (arc if subtype == 'Polygon' else 0.0)
        rect = [rx1 - pad, ry1 - pad, rx2 + pad, ry2 + pad]
        W, H = rect[2] - rect[0], rect[3] - rect[1]
        # Inner geometry in BBox space (origin at 0,0), inset by pad.
        ix1, iy1 = pad, pad
        ix2, iy2 = W - pad, H - pad

        if bw_pt > 0 and bc:
            ops.append(_rg(bc, True)); ops.append(f'{bw_pt:.3f} w')
            if dashes:
                ops.append(_dash_op())
        if fc:
            ops.append(_rg(fc, False))
        paint = 'B' if (fc and bw_pt > 0 and bc) else ('f' if fc else 'S')

        if subtype == 'Square':
            ops.append(f'{ix1:.3f} {iy1:.3f} {ix2-ix1:.3f} {iy2-iy1:.3f} re')
            ops.append(paint)
        elif subtype == 'Polygon':       # revision cloud — bumpy perimeter, stroke only
            ops += _cloud_path_ops(ix1, iy1, ix2, iy2, arc)
            ops.append('S')
        else:  # Circle → ellipse via 4 Bézier arcs
            cx, cy = (ix1 + ix2) / 2.0, (iy1 + iy2) / 2.0
            erx, ery = (ix2 - ix1) / 2.0, (iy2 - iy1) / 2.0
            k = 0.5522847498
            ox, oy = erx * k, ery * k
            ops.append(f'{cx+erx:.3f} {cy:.3f} m')
            ops.append(f'{cx+erx:.3f} {cy+oy:.3f} {cx+ox:.3f} {cy+ery:.3f} {cx:.3f} {cy+ery:.3f} c')
            ops.append(f'{cx-ox:.3f} {cy+ery:.3f} {cx-erx:.3f} {cy+oy:.3f} {cx-erx:.3f} {cy:.3f} c')
            ops.append(f'{cx-erx:.3f} {cy-oy:.3f} {cx-ox:.3f} {cy-ery:.3f} {cx:.3f} {cy-ery:.3f} c')
            ops.append(f'{cx+ox:.3f} {cy-ery:.3f} {cx+erx:.3f} {cy-oy:.3f} {cx+erx:.3f} {cy:.3f} c')
            ops.append(paint)

    else:  # Line
        x1, y1, x2, y2 = [float(v) for v in geom]
        ah = max(8.0, bw_pt * 3.5)        # arrowhead size
        minx, miny = min(x1, x2), min(y1, y2)
        maxx, maxy = max(x1, x2), max(y1, y2)
        pad = bw_pt / 2.0 + ah + 1.0
        rect = [minx - pad, miny - pad, maxx + pad, maxy + pad]
        ox_, oy_ = rect[0], rect[1]       # BBox origin offset
        ax1, ay1 = x1 - ox_, y1 - oy_
        ax2, ay2 = x2 - ox_, y2 - oy_

        if bw_pt > 0 and bc:
            ops.append(_rg(bc, True)); ops.append(f'{bw_pt:.3f} w')
        else:
            ops.append('0 0 0 RG'); ops.append('1 w')
        if dashes:
            ops.append(_dash_op())
        ops.append(f'{ax1:.3f} {ay1:.3f} m {ax2:.3f} {ay2:.3f} l S')
        if dashes:
            ops.append('[] 0 d')          # arrowhead stays solid

        def _arrow_head(tipx, tipy, fromx, fromy):
            """Two barbs opening back from (tip) towards (from)."""
            ang = math.atan2(tipy - fromy, tipx - fromx)
            spread = math.radians(28)
            for sgn in (+1, -1):
                hx = tipx - ah * math.cos(ang + sgn * spread)
                hy = tipy - ah * math.sin(ang + sgn * spread)
                ops.append(f'{tipx:.3f} {tipy:.3f} m {hx:.3f} {hy:.3f} l S')

        ends = style.get('line_ends')
        if ends:
            # v3.5 line ends: the same rules as a polyline's ends.
            col = bc if (bw_pt > 0 and bc) else [0.0, 0.0, 0.0]
            ops.append(f'{col[0]:.4f} {col[1]:.4f} {col[2]:.4f} rg')
            ops.extend(_line_end_ops(ends[0], (ax1, ay1), (ax2, ay2), ah, bw_pt))
            ops.extend(_line_end_ops(ends[1], (ax2, ay2), (ax1, ay1), ah, bw_pt))
        else:
            if style.get('arrow'):
                _arrow_head(ax2, ay2, ax1, ay1)
            if style.get('arrow_start'):        # double-ended arrow
                _arrow_head(ax1, ay1, ax2, ay2)

    ops.append('Q')
    stream_bytes = '\n'.join(ops).encode('latin-1', errors='replace')

    W, H = rect[2] - rect[0], rect[3] - rect[1]
    xobj = DecodedStreamObject()
    xobj.set_data(stream_bytes)
    xobj[NameObject('/Type')]    = NameObject('/XObject')
    xobj[NameObject('/Subtype')] = NameObject('/Form')
    xobj[NameObject('/BBox')]    = ArrayObject([
        FloatObject(0.0), FloatObject(0.0), FloatObject(W), FloatObject(H)])
    # Map BBox(0..W,0..H) onto the page-space /Rect via /Matrix translation.
    xobj[NameObject('/Matrix')]  = ArrayObject([
        FloatObject(1), FloatObject(0), FloatObject(0), FloatObject(1),
        FloatObject(rect[0]), FloatObject(rect[1])])
    ap_ref = writer._add_object(xobj)
    ann_obj[NameObject('/AP')] = writer._add_object(
        DictionaryObject({NameObject('/N'): ap_ref}))
    return rect
