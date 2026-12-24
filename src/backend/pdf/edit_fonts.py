"""Fonts for text written into a page: choosing the face, reusing the document's
own, and making a replacement fit the space it goes into."""
from pypdf.generic import DictionaryObject
from pypdf.generic import NameObject
import logging
import re
from platform_io import font_assets as _font_assets

logger = logging.getLogger(__name__)


# Cap-height ratios (capHeight / em) for the base-14 standard fonts.  Bundled
# fonts are looked up via font_assets.  Used to convert a measured visual glyph
# height (e.g. from OCR) into the em size that renders at that height.
_BASE14_CAP_H = {
    'Helvetica': 0.718, 'Helvetica-Bold': 0.718,
    'Helvetica-Oblique': 0.718, 'Helvetica-BoldOblique': 0.718,
    'Times-Roman': 0.662, 'Times-Bold': 0.676,
    'Times-Italic': 0.653, 'Times-BoldItalic': 0.676,
    'Courier': 0.571, 'Courier-Bold': 0.571,
    'Courier-Oblique': 0.571, 'Courier-BoldOblique': 0.571,
}


def _cap_ratio(rl_font):
    """Cap-height/em ratio for any logical font (bundled or base-14)."""
    r = _font_assets.cap_height_ratio(rl_font)
    if r is not None:
        return r
    return _BASE14_CAP_H.get(rl_font, 0.718)


# PDF font-descriptor /Flags bits (PDF 32000-1 §9.8.2) — passed through from
# pdfium's per-char FPDFText_GetFontInfo so style/family detection no longer
# depends on the font NAME alone (subset fonts often have meaningless names).
_FD_FIXED_PITCH = 1 << 0
_FD_SERIF       = 1 << 1
_FD_ITALIC      = 1 << 6
_FD_FORCE_BOLD  = 1 << 18


def _safe_rl_font(name, flags=0, weight=0):
    """Map a native PDF font name to a logical editor font.

    Phase C — native font matching: recognised typeface families are mapped to
    the *bundled* faces (Calibri/Arial/TimesNR/CourierNew via Carlito/Liberation)
    so an edited native run embeds and previews as a close match to the original
    instead of collapsing to base-14 Helvetica.  This is deterministic — we know
    the real /BaseFont name, no glyph-image guessing.

    *flags* (font-descriptor /Flags) and *weight* (OS/2 weight class, 400=regular
    700=bold) refine the match when available: bold/italic faces whose name does
    not say so (common in subsetted fonts) are still detected, and unrecognised
    names with the Serif/FixedPitch descriptor bits map to the matching bundled
    family rather than collapsing to Helvetica.

    Liberation Sans/Serif/Mono are metric-identical to Arial/Times/Courier, so
    mapping those to the bundled faces is visually lossless and adds true WYSIWYG
    + portability (the font travels with the file).  Genuinely unrecognised fonts
    fall back to base-14 Helvetica (unchanged behaviour, no embedding).
    """
    n = (name or '').lower()
    if '+' in n:                       # strip subset prefix (ABCDEF+Arial-Bold)
        n = n.split('+', 1)[1]
    flags  = flags or 0
    weight = weight or 0
    # Weight 700+ only.  pdfium's FPDFText_GetFontWeight ESTIMATES the weight
    # (StemV x 5) when the descriptor has no /FontWeight, and a REGULAR face
    # with a sturdy stem lands on 600: Century Gothic (StemV 120) read as bold
    # and every edit came back heavier than the text it replaced (v3.4).
    # A genuine semibold says so in its name.
    is_bold   = (any(x in n for x in ('bold', 'black', 'heavy', 'semibold', 'demibold', 'demi'))
                 or weight >= 700 or bool(flags & _FD_FORCE_BOLD))
    is_italic = (any(x in n for x in ('italic', 'oblique', 'slant'))
                 or bool(flags & _FD_ITALIC))

    def _variant(base):
        if is_bold and is_italic: return base + '-BoldItalic'
        if is_bold:               return base + '-Bold'
        if is_italic:             return base + '-Italic'
        return base

    # Monospace / typewriter
    if any(x in n for x in ('courier', 'mono', 'consol', 'inconsolata', 'typewriter')):
        return _variant('CourierNew')
    # Sans faces whose names would otherwise trip the serif list below
    # ("Century Gothic" contains "century") or that set the descriptor's Serif
    # bit regardless (Century Gothic's subsets do).  Checked FIRST.
    if any(x in n for x in ('gothic', 'futura', 'avant', 'gill', 'montserrat',
                            'poppins', 'raleway', 'nunito', 'myriad', 'frutiger',
                            'univers', 'sans serif', 'sansserif', 'sans-serif')):
        return _variant('Arial')
    # Serif
    if any(x in n for x in ('times', 'roman', 'serif', 'georgia', 'garamond', 'cambria',
                            'minion', 'palatino', 'antiqua', 'century', 'plantin',
                            'caslon', 'baskerville', 'sabon', 'constantia')):
        return _variant('TimesNR')
    # Calibri family
    if any(x in n for x in ('calibri', 'carlito')):
        return _variant('Calibri')
    # Other common humanist/grotesque sans → Arial (metric-identical to Arial/Helvetica)
    if any(x in n for x in ('arial', 'helvetica', 'liberation sans', 'segoe', 'verdana',
                            'tahoma', 'trebuchet', 'franklin', 'open sans', 'roboto',
                            'lato', 'corbel', 'candara', 'sans')):
        return _variant('Arial')

    # Name unrecognised — classify by descriptor flags when present
    if flags & _FD_FIXED_PITCH:
        return _variant('CourierNew')
    if flags & _FD_SERIF:
        return _variant('TimesNR')

    # Unrecognised → base-14 Helvetica (no embedding, unchanged behaviour)
    if is_bold and is_italic: return 'Helvetica-BoldOblique'
    if is_bold:               return 'Helvetica-Bold'
    if is_italic:             return 'Helvetica-Oblique'
    return 'Helvetica'


# ── Fitting a replacement into the space its original occupied ───────────────
# PDF is fixed-layout: injected text cannot push its neighbours along, so a
# replacement longer than the run it replaces simply draws over the next word.
# ("Invoice No: 106688" edited to "Statement" rendered as "StatementNo: 106688".)
# The only honest fix is to measure the gap and make the text fit it.
#
# Condense first (Tz), shrink only if condensing is not enough: Tz keeps the
# baseline, the cap height and the line's optical rhythm, so a few percent is
# invisible, whereas a smaller font size is immediately obvious next to its
# unchanged neighbours.
_FIT_MIN_TZ    = 80.0   # below this, condensing starts to look like a defect
_FIT_MIN_SCALE = 0.55   # and below this the text is too small to be worth having
_FIT_GAP_PTS   = 0.25   # hairline of clearance once we are reflowing anyway
_FIT_BAND      = 0.35   # share of height that must overlap to count as same-line

# Adjacent runs on a justified or kerned line sit a point or two apart, and
# extraction rounds their boxes, so a sub-point overrun is inside the noise.
# Without this every other edit would be condensed for an overlap nobody could
# see, which is its own kind of wrong.
_FIT_SLACK_PTS = 1.0


def _same_line_neighbour_x(orig, elements, skip_ids):
    """Left edge of the nearest thing to the RIGHT of *orig* on its own line,
    or None when the rest of the line is free.

    None means "do not constrain".  That is deliberate: with no measured
    obstacle there is nothing to collide with, and inventing a page-edge limit
    would mean guessing at a coordinate frame for no benefit.
    """
    try:
        ox, oy  = float(orig['x']), float(orig['y'])
        ox2     = float(orig['x2'])
        oy2     = float(orig['y2'])
    except (KeyError, TypeError, ValueError):
        return None
    oh = max(oy2 - oy, 0.1)
    best = None
    for el in elements:
        if el is orig or el.get('type') != 'text' or el.get('deleted'):
            continue
        if el.get('id') in skip_ids:      # being deleted or moved away: not an obstacle
            continue
        try:
            ex, ey, ey2 = float(el['x']), float(el['y']), float(el['y2'])
        except (KeyError, TypeError, ValueError):
            continue
        # Same line? Measure vertical overlap rather than comparing baselines:
        # OCR boxes on one line vary with ascenders and descenders.
        ov = min(oy2, ey2) - max(oy, ey)
        if ov < _FIT_BAND * min(oh, max(ey2 - ey, 0.1)):
            continue
        # To the right? Compare against our own START, so a neighbour whose box
        # slightly overlaps ours (common in OCR) still counts.
        if ex <= ox + 0.5:
            continue
        if best is None or ex < best:
            best = ex
    return best


def _fit_to_available(text, size, rl_font, x, limit_x, min_x2=None, measure=None):
    """(size, tz, overflows) for rendering *text* inside limit_x.

    Returns the original size and no scaling whenever the text already fits —
    the overwhelmingly common case — so a normal edit is byte-for-byte what it
    was before this existed.

    `overflows` is True when even the floors leave the text wider than the gap.
    The floors are not a failure to try harder: replacing a word with a sentence
    cannot be made to fit AND stay readable, and silently rendering 3pt text
    loses the content just as surely as overlapping does.  So this fits as far
    as it can and says when that was not far enough, which is the one thing the
    caller cannot work out for itself.
    """
    # Never eat the word space.  Stopping just short of the next word's ink is
    # technically not an overlap, but "Invoice No:" edited to "Statement" then
    # reads "StatementNo:" — the complaint in a different costume.  So keep as
    # much of the gap the original left as a space in this font would occupy.
    keep = _FIT_GAP_PTS
    # *measure* (text, size) -> width, for text set in the DOCUMENT'S own font
    # (_NativeFont), whose widths are not in any bundled face.
    _sw = measure or (lambda t, sz: _font_assets.string_width(rl_font, t, sz))
    space = _sw(' ', size) or size * 0.25
    if min_x2 is not None:
        trailing = limit_x - float(min_x2)
        if trailing > 0:
            keep = max(keep, min(trailing, space))
    avail = (limit_x - keep) - x
    # And the replacement is ALWAYS allowed at least the room the original had.
    # Extraction routinely reports a neighbouring run starting inside the
    # previous one's box — adjacent runs, kerned pairs, slack OCR boxes — and
    # taking that at face value condensed a replacement that was SHORTER than
    # what it replaced.  Nothing that fits where the original sat can make the
    # page worse than it already was.
    if min_x2 is not None:
        avail = max(avail, float(min_x2) - x)
    natural = _sw(text, size)
    if avail <= 0:
        # Nowhere to put it at all; squashing to nothing would be worse.
        return size, 100.0, natural > 0
    if natural <= 0 or natural <= avail + _FIT_SLACK_PTS:
        return size, 100.0, False
    # Acting at all, so aim for a hairline of clearance rather than dead level.
    target = max(avail - _FIT_GAP_PTS, 0.1)
    tz = max(_FIT_MIN_TZ, (target / natural) * 100.0)
    if natural * (tz / 100.0) <= target:
        return size, tz, False
    # Condensing alone is not enough — take the rest out of the font size.
    scale = max(_FIT_MIN_SCALE, target / (natural * (tz / 100.0)))
    return size * scale, tz, (natural * (tz / 100.0) * scale) > avail + 0.5


_NATIVE_SIMPLE_SUBTYPES = ('/TrueType', '/Type1', '/MMType1')
_TOUNI_PAIR  = re.compile(rb'<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>')
_TOUNI_RANGE = re.compile(rb'<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]+>|\[[^\]]*\])')


def _norm_font_name(name):
    n = str(name or '').lstrip('/')
    if '+' in n[:8]:
        n = n.split('+', 1)[1]
    return re.sub(r'[^a-z0-9]', '', n.lower())


def _utf16_hex(h):
    try:
        return bytes.fromhex(h.decode() if isinstance(h, bytes) else h).decode('utf-16-be')
    except Exception:
        return None


def _parse_to_unicode(data):
    """{code: unicode string} from a ToUnicode CMap (bfchar + bfrange)."""
    out = {}
    for blk in re.findall(rb'beginbfchar(.*?)endbfchar', data, re.S):
        for a, b in _TOUNI_PAIR.findall(blk):
            u = _utf16_hex(b)
            if u is not None:
                out[int(a, 16)] = u
    for blk in re.findall(rb'beginbfrange(.*?)endbfrange', data, re.S):
        for a, b, dst in _TOUNI_RANGE.findall(blk):
            lo, hi = int(a, 16), int(b, 16)
            if hi - lo > 0xFFFF:
                continue
            if dst.startswith(b'['):
                for i, h in enumerate(re.findall(rb'<([0-9A-Fa-f]+)>', dst)):
                    u = _utf16_hex(h)
                    if u is not None:
                        out[lo + i] = u
            else:
                base = _utf16_hex(dst[1:-1])
                if not base:
                    continue
                for i, code in enumerate(range(lo, hi + 1)):
                    out[code] = base[:-1] + chr(ord(base[-1]) + i)
    return out


class _NativeFont:
    """A simple font already on the page, usable for new text when it has
    every glyph the text needs."""

    def __init__(self, ref, uni_to_code, widths, first_char, missing_w):
        self.ref = ref
        self.uni_to_code = uni_to_code
        self.widths = widths
        self.first_char = first_char
        self.missing_w = missing_w
        self.res_name = None

    # -- discovery ----------------------------------------------------------
    @classmethod
    def find(cls, page, font_name):
        """The font named *font_name* (pdfium's name for the run) among the
        page's resources and those of its form XObjects, or None."""
        want = _norm_font_name(font_name)
        if not want:
            return None
        try:
            for ref, fdict in cls._walk_fonts(page.get('/Resources'), 0, set()):
                if _norm_font_name(fdict.get('/BaseFont')) == want:
                    nf = cls._from_dict(ref, fdict)
                    if nf is not None:
                        return nf
        except Exception:
            logger.debug('[NATIVE_FONT] lookup failed', exc_info=True)
        return None

    @classmethod
    def _walk_fonts(cls, res, depth, seen):
        if res is None or depth > 4:
            return
        res = res.get_object()
        fonts = res.get('/Font')
        if fonts is not None:
            fonts = fonts.get_object()
            for k in fonts:
                ref = fonts.raw_get(k) if hasattr(fonts, 'raw_get') else fonts[k]
                yield ref, fonts[k].get_object()
        xobjs = res.get('/XObject')
        if xobjs is not None:
            xobjs = xobjs.get_object()
            for k in xobjs:
                xo = xobjs[k].get_object()
                if id(xo) in seen or xo.get('/Subtype') != '/Form':
                    continue
                seen.add(id(xo))
                yield from cls._walk_fonts(xo.get('/Resources'), depth + 1, seen)

    @classmethod
    def _from_dict(cls, ref, f):
        if f.get('/Subtype') not in _NATIVE_SIMPLE_SUBTYPES:
            return None
        widths = f.get('/Widths')
        if widths is None:
            return None
        widths = [float(w) for w in widths.get_object()]
        first = int(f.get('/FirstChar', 0))
        fd = f.get('/FontDescriptor')
        fd = fd.get_object() if fd is not None else {}
        missing = float(fd.get('/MissingWidth', 0) or 0)
        u2c = {}
        tu = f.get('/ToUnicode')
        if tu is not None:
            for code, u in _parse_to_unicode(tu.get_object().get_data()).items():
                if 0 <= code <= 255 and len(u) == 1 and u not in u2c:
                    u2c[u] = code
        else:
            enc = f.get('/Encoding')
            enc = enc.get_object() if enc is not None else None
            if enc != '/WinAnsiEncoding':
                return None          # an encoding we would have to guess at
            for code in range(32, 256):
                try:
                    u = bytes([code]).decode('cp1252')
                except UnicodeDecodeError:
                    continue
                u2c.setdefault(u, code)
        if not u2c:
            return None
        return cls(ref, u2c, widths, first, missing)

    # -- use ----------------------------------------------------------------
    def _w(self, code):
        i = code - self.first_char
        if 0 <= i < len(self.widths):
            return self.widths[i]
        return self.missing_w

    def can_draw(self, text):
        """Every character mapped, with a real advance (a subset keeps the
        code slots of glyphs it dropped, at width 0).  A space it lacks is
        fine: it becomes a positioning gap (see tj_items)."""
        if not text:
            return False
        for ch in text:
            if ch == ' ' and ' ' not in self.uni_to_code:
                continue
            code = self.uni_to_code.get(ch)
            if code is None or (ch != ' ' and self._w(code) <= 0):
                return False
        return True

    def _space_units(self):
        code = self.uni_to_code.get(' ')
        return self._w(code) if code is not None else 278.0

    def width(self, text, size):
        total = 0.0
        for ch in text:
            code = self.uni_to_code.get(ch)
            total += self._w(code) if code is not None else (
                self._space_units() if ch == ' ' else 0.0)
        return total / 1000.0 * size

    def tj_items(self, text):
        """TJ array body: hex strings, with an unmapped space turned into a
        negative adjustment of one space's width."""
        parts, buf = [], bytearray()
        for ch in text:
            code = self.uni_to_code.get(ch)
            if code is None and ch == ' ':
                if buf:
                    parts.append('<%s>' % buf.hex()); buf = bytearray()
                parts.append('%d' % -round(self._space_units()))
            else:
                buf.append(code)
        if buf:
            parts.append('<%s>' % buf.hex())
        return ' '.join(parts)

    def resource_name(self, page):
        """Name the font is reachable by from the PAGE's own /Font dict (our
        injected block runs at page level), adding it there if it lived only
        inside a form XObject."""
        if self.res_name:
            return self.res_name
        res = page['/Resources'].get_object()
        if '/Font' not in res:
            res[NameObject('/Font')] = DictionaryObject()
        fonts = res['/Font'].get_object()
        target = self.ref.get_object()
        for k in fonts:
            if fonts[k].get_object() is target:
                self.res_name = k
                return k
        i = 1
        while '/PWNF%d' % i in fonts:
            i += 1
        self.res_name = '/PWNF%d' % i
        fonts[NameObject(self.res_name)] = self.ref
        return self.res_name


def _rl_to_basefont(rl_font):
    return {
        'Helvetica':            'Helvetica',
        'Helvetica-Bold':       'Helvetica-Bold',
        'Helvetica-Oblique':    'Helvetica-Oblique',
        'Helvetica-BoldOblique':'Helvetica-BoldOblique',
        'Times-Roman':          'Times-Roman',
        'Times-Bold':           'Times-Bold',
        'Times-Italic':         'Times-Italic',
        'Courier':              'Courier',
        'Courier-Bold':         'Courier-Bold',
    }.get(rl_font, 'Helvetica')


def _ensure_font(writer, page, base_font_name):
    """Ensure font is in page /Resources and return its resource name string."""

    # Resolve existing resources (may be an indirect ref after writer.append())
    res_ref = page.get('/Resources')
    old_resources = res_ref.get_object() if hasattr(res_ref, 'get_object') else res_ref
    if old_resources is None:
        old_resources = DictionaryObject()

    # Resolve existing /Font sub-dict
    fonts_ref = old_resources.get('/Font')
    if hasattr(fonts_ref, 'get_object'):
        fonts = fonts_ref.get_object()
    elif fonts_ref is not None:
        fonts = fonts_ref
    else:
        fonts = DictionaryObject()

    # Check if already present — early return, no resource rebuild needed.
    #
    # The match must be strict: callers emit one-byte WinAnsi strings via
    # `(text) Tj`, so reusing a /Type0 composite (/Identity-H consumes bytes in
    # PAIRS) renders the text as CJK CIDs or as nothing at all — the edited word
    # silently disappears.  A subset-prefixed font (BCDEEE+Helvetica) is unsafe
    # for the same reason plus a second one: it carries only the glyphs the
    # document already used, so newly typed characters come out blank.  Hence
    # exact base name, simple subtype, explicit WinAnsiEncoding — which a font
    # we created on an earlier pass always satisfies.  (font_assets.
    # ensure_embedded_font applies the same rule for bundled faces.)
    for name, ref in fonts.items():
        try:
            obj  = ref.get_object() if hasattr(ref, 'get_object') else ref
            base = str(obj.get('/BaseFont', '')).lstrip('/')
            if (base == base_font_name
                    and str(obj.get('/Subtype', '')) in ('/Type1', '/TrueType')
                    and str(obj.get('/Encoding', '')) == '/WinAnsiEncoding'):
                return str(name)
        except Exception:
            pass

    # Add new standard Type1 font as an indirect object
    nums = []
    for k in fonts.keys():
        try:
            nums.append(int(str(k).lstrip('/F').lstrip('F')))
        except Exception:
            pass
    next_num  = max(nums, default=0) + 1
    new_name  = '/F' + str(next_num)
    font_dict = DictionaryObject({
        NameObject('/Type'):     NameObject('/Font'),
        NameObject('/Subtype'):  NameObject('/Type1'),
        NameObject('/BaseFont'): NameObject('/' + base_font_name),
        NameObject('/Encoding'): NameObject('/WinAnsiEncoding'),
    })
    fonts[NameObject(new_name)] = writer._add_object(font_dict)

    # Build a brand-new DictionaryObject for resources.  In-place mutation of
    # the object returned by get_object() is not reliable in pypdf 5.x after
    # writer.append(): the writer may have cloned the reader's object into its
    # pool but still serialise the original, so mutations are silently lost.
    # Assigning a fresh dict directly to the page guarantees the change is
    # written regardless of pypdf's internal object-identity tracking.
    new_resources = DictionaryObject()
    for k, v in old_resources.items():
        new_resources[NameObject(str(k))] = v
    new_resources[NameObject('/Font')] = fonts
    page[NameObject('/Resources')] = new_resources
    return new_name


def _safe_pdf_str(text):
    """Encode text as a PDF string literal (latin-1 with escape sequences)."""
    parens = {'(', ')', '\\'}
    result = []
    for ch in text:
        o = ord(ch)
        if ch in parens:
            result.append('\\' + ch)
        elif 32 <= o <= 126:
            result.append(ch)
        elif o <= 255:
            result.append('\\%03o' % o)
        else:
            result.append('?')
    return ''.join(result)
