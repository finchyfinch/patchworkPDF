"""Taking content OUT of a page: letters, pictures, drawn shapes and notes.

Redact, Edit text, Delete and "remove what is cropped off" all promise that
something is gone, so this works on single letters (not on whole runs of text,
which start outside the box as often as in it), follows form XObjects, and then
CHECKS: `erase` renders the result's text layer and reports what is still there.

Coordinates are absolute PDF user space (y up), the frame a page's content
stream starts in.  Every function here holds _NATIVE_LOCK for itself."""
import io
import logging
import re
import zlib

from pdf.ocr_utils import _NATIVE_LOCK

logger = logging.getLogger(__name__)

_FORM_DEPTH = 12
_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

# ── Reading a content stream ─────────────────────────────────────────────────
# Byte spans rather than parsed objects: everything that is not removed stays
# exactly as it was, our own `% pw_inj` comments included.
_TOKEN = re.compile(rb'''
    (?P<ws>[\x00\t\n\x0c\r ]+)
  | (?P<comment>%[^\r\n]*)
  | (?P<num>[+-]?(?:\d+\.?\d*|\.\d+)(?:-\d*)?(?=[\x00\t\n\x0c\r ()<>\[\]{}/%]|$))
  | (?P<op>[A-Za-z'"][A-Za-z0-9*'"]*)
  | (?P<name>/[^\x00\t\n\x0c\r ()<>\[\]{}/%]*)
  | (?P<str>\((?:[^()\\]|\\.)*\))
  | (?P<open>\()
  | (?P<dict><<|>>)
  | (?P<hex><[0-9A-Fa-f\x00\t\n\x0c\r ]*>)
  | (?P<arr>[\[\]])
  | (?P<junk>[^\x00\t\n\x0c\r ()<>\[\]{}/%]+|.)
''', re.X | re.S)

_ESC = {b'n': b'\n', b'r': b'\r', b't': b'\t', b'b': b'\b', b'f': b'\f'}


def _unescape(raw):
    def one(m):
        s = m.group(1)
        if s[:1] in b'01234567':
            return bytes([int(s, 8) & 255])
        if s in (b'\n', b'\r', b'\r\n'):
            return b''
        return _ESC.get(s, s)
    return re.sub(rb'\\([0-7]{1,3}|\r\n|.)', one, raw, flags=re.S)


def _hex(raw):
    s = re.sub(rb'[^0-9A-Fa-f]', b'', raw)
    return bytes.fromhex((s + b'0' * (len(s) % 2)).decode('ascii'))


def _number(raw):
    try:
        return float(raw)
    except ValueError:
        m = re.match(rb'[+-]?\d*\.?\d*', raw)       # "12.5-3", seen in the wild
        try:
            return float(m.group(0))
        except ValueError:
            return 0.0


def _operators(data):
    """Yield (operator, operands, start of the first operand, end).  An operand
    is (kind, start, end), or ('str', start, end, value)."""
    pos, n, operands = 0, len(data), []
    match = _TOKEN.match
    while pos < n:
        m = match(data, pos)
        kind, s, e = m.lastgroup, pos, m.end()
        pos = e
        if kind in ('ws', 'comment'):
            continue
        if kind == 'open':                          # nested brackets
            depth, i = 1, s + 1
            while i < n and depth:
                c = data[i]
                if c == 92:
                    i += 1
                elif c == 40:
                    depth += 1
                elif c == 41:
                    depth -= 1
                i += 1
            pos = e = min(i, n)
            kind = 'str'
        if kind == 'str':
            operands.append(('str', s, e, _unescape(data[s + 1:e - 1])))
        elif kind == 'hex':
            operands.append(('str', s, e, _hex(data[s:e])))
        elif kind == 'op':
            word = data[s:e]
            if word in (b'true', b'false', b'null'):
                operands.append(('word', s, e))
                continue
            if word == b'BI':
                pos = e = _inline_image_end(data, e)
            yield word, operands, (operands[0][1] if operands else s), e
            operands = []
        else:
            operands.append((kind, s, e))


def _inline_image_end(data, pos):
    m = re.compile(rb'[\x00\t\n\x0c\r ]ID[\x00\t\n\x0c\r ]').search(data, pos)
    i = m.end() if m else pos
    for end in re.compile(rb'[\x00\t\n\x0c\r ]EI(?=[\x00\t\n\x0c\r /Q]|$)').finditer(data, i):
        if all(b in b'\t\n\r' or 32 <= b < 127 for b in data[end.end():end.end() + 12]):
            return end.end()
    return len(data)


def _mul(m, n):
    """m applied first, then n."""
    return (m[0] * n[0] + m[1] * n[2], m[0] * n[1] + m[1] * n[3],
            m[2] * n[0] + m[3] * n[2], m[2] * n[1] + m[3] * n[3],
            m[4] * n[0] + m[5] * n[2] + n[4], m[4] * n[1] + m[5] * n[3] + n[5])


def _at(m, x, y):
    return m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5]


# ── Fonts: only how wide each letter is ──────────────────────────────────────

_BASE14 = {'arial': 'Helvetica', 'helvetica': 'Helvetica', 'times': 'Times-Roman',
           'courier': 'Courier', 'symbol': 'Symbol', 'zapf': 'ZapfDingbats'}


def _num(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


class _Font:
    """Splits a string into letters and knows their widths (in em).  `sure` is
    False when the encoding is one we cannot split."""

    def __init__(self, font):
        self.sure, self.wide, self.scale = True, False, 0.001
        self.widths, self.default = {}, 0.5
        self.spaces = self.cids = None
        try:
            self._read(font)
        except Exception as exc:
            logger.info(f'[erase] font not understood: {exc}')
            self.sure = False

    def _read(self, font):
        if font is None:
            self.sure = False
            return
        subtype = str(font.get('/Subtype'))
        if subtype == '/Type0':
            return self._read_composite(font)
        if subtype == '/Type3':
            m = font.get('/FontMatrix')
            self.scale = abs(_num(m[0], 0.001)) if m is not None else 0.001
        ws = font.get('/Widths')
        desc = font.get('/FontDescriptor')
        if ws is not None:
            first = int(font.get('/FirstChar', 0))
            self.default = _num(desc.get('/MissingWidth', 0)) * self.scale if desc is not None else 0.0
            self.widths = {first + i: _num(w) * self.scale for i, w in enumerate(ws)}
            return
        from reportlab.pdfbase import pdfmetrics
        base = str(font.get('/BaseFont', ''))[1:].split('+')[-1]
        low = base.lower()
        face = next((v for k, v in _BASE14.items() if k in low), 'Helvetica')
        bold, slant = 'bold' in low, 'italic' in low or 'oblique' in low
        if face in ('Helvetica', 'Courier') and (bold or slant):
            face += '-' + ('Bold' if bold else '') + ('Oblique' if slant else '')
        elif face == 'Times-Roman' and (bold or slant):
            face = 'Times-' + ('Bold' if bold else '') + ('Italic' if slant else '')
        self.widths = {i: w / 1000 for i, w in enumerate(pdfmetrics.getFont(face).widths)}

    def _read_composite(self, font):
        import pikepdf
        self.wide = True
        enc = font.get('/Encoding')
        if isinstance(enc, pikepdf.Stream):
            self._read_cmap(enc.read_bytes())
            if str(enc.get('/WMode', 0)) == '1':
                self.sure = False
        else:
            name = str(enc)
            if name.endswith('V') or not re.search('Identity|UCS2|UTF16', name):
                self.sure = False                   # vertical, or bytes of mixed length
        cid = font['/DescendantFonts'][0]
        self.default = _num(cid.get('/DW', 1000), 1000.0) / 1000
        w = list(cid.get('/W') or [])
        i = 0
        while i + 1 < len(w):
            first = int(w[i])
            if isinstance(w[i + 1], pikepdf.Array):
                for k, v in enumerate(w[i + 1]):
                    self.widths[first + k] = _num(v) / 1000
                i += 2
            else:
                if i + 2 >= len(w):
                    break
                for c in range(first, min(int(w[i + 1]), first + 65535) + 1):
                    self.widths[c] = _num(w[i + 2]) / 1000
                i += 3

    def _read_cmap(self, data):
        self.spaces, self.cids = [], {}
        for kind, body in re.findall(rb'begin(codespacerange|cidrange|cidchar)(.*?)end\1', data, re.S):
            if kind == b'codespacerange':
                for a, b in re.findall(rb'<([^>]*)>\s*<([^>]*)>', body):
                    self.spaces.append((_hex(a), _hex(b)))
            elif kind == b'cidrange':
                for a, b, c in re.findall(rb'<([^>]*)>\s*<([^>]*)>\s*(\d+)', body):
                    lo, hi, n = _hex(a), _hex(b), int(c)
                    for k in range(min(int.from_bytes(hi, 'big') - int.from_bytes(lo, 'big'), 65535) + 1):
                        self.cids[(int.from_bytes(lo, 'big') + k).to_bytes(len(lo), 'big')] = n + k
            else:
                for a, c in re.findall(rb'<([^>]*)>\s*(\d+)', body):
                    self.cids[_hex(a)] = int(c)
        if not self.spaces:
            self.sure = False

    def letters(self, s):
        """[(bytes, width in em, is a one-byte space)]"""
        if not self.wide:
            return [(s[i:i + 1], self.widths.get(c, self.default), c == 32) for i, c in enumerate(s)]
        out, i = [], 0
        while i < len(s):
            k = 2
            if self.spaces:
                k = next((len(a) for a, b in self.spaces
                          if len(s) - i >= len(a) and all(
                              x <= y <= z for x, y, z in zip(a, s[i:i + len(a)], b))),
                         len(self.spaces[0][0])) or 1
            code = s[i:i + k]
            cid = self.cids.get(code, 0) if self.cids is not None else int.from_bytes(code, 'big')
            out.append((code, self.widths.get(cid, self.default), code == b' '))
            i += k
        return out


# ── Walking the page ─────────────────────────────────────────────────────────

class _State:
    __slots__ = ('ctm', 'font', 'size', 'tc', 'tw', 'tz', 'tl', 'rise')

    def __init__(self, ctm):
        self.ctm, self.font, self.size = ctm, None, 1.0
        self.tc = self.tw = self.tl = self.rise = 0.0
        self.tz = 1.0

    def copy(self):
        new = _State(self.ctm)
        for k in self.__slots__:
            setattr(new, k, getattr(self, k))
        return new


# Where a letter's body is, in em: nine points between the baseline and the top
# of a small letter.  Counting points works at any angle.
_BODY = [(x, y) for x in (1 / 6, .5, 5 / 6) for y in (.08, .30, .55)]
_TALL = _BODY + [(x, y) for x in (1 / 6, .5, 5 / 6) for y in (-.2, .75, .9)]


class _Walker:
    def __init__(self, pdf, rects, *, text, colour, shapes, greedy):
        self.pdf, self.rects = pdf, rects
        self.text, self.colour, self.shapes, self.greedy = text, colour, shapes, greedy
        self.fonts, self.removed = {}, 0
        self.replaced, self.kept, self.dicts = {}, set(), []

    # -- helpers
    def _hits(self, m, w):
        pts = _TALL if self.greedy else _BODY
        n = 0
        for x, y in pts:
            px, py = _at(m, x * w, y)
            if any(a <= px <= c and b <= py <= d for a, b, c, d in self.rects):
                n += 1
        if self.greedy:
            return n > 0
        if n >= 5:
            return True
        cx, cy = _at(m, w / 2, .3)
        return any(a <= cx <= c and b <= cy <= d for a, b, c, d in self.rects)

    def _font(self, resources, name):
        try:
            f = resources['/Font'][name]
        except Exception:
            return _Font(None)
        key = f.objgen if f.is_indirect else (id(resources), name)
        if key not in self.fonts:
            self.fonts[key] = _Font(f)
        return self.fonts[key]

    # -- one content stream
    def stream(self, data, resources, ctm, depth=0, inherited=None):
        """The stream without what is under the boxes, or None if unchanged."""
        edits = []
        g = inherited.copy() if inherited else _State(ctm)
        g.ctm = ctm
        stack, marks = [], []
        tm = lm = _IDENTITY
        subpaths, clipping = [], False
        for op, args, start, end in _operators(data):
            if op == b'q':
                stack.append(g.copy())
            elif op == b'Q':
                if stack:
                    g = stack.pop()
            elif op == b'cm' and len(args) >= 6:
                g.ctm = _mul(self._nums(data, args[-6:]), g.ctm)
            elif op == b'BT':
                tm = lm = _IDENTITY
            elif op == b'Tf' and len(args) >= 2:
                g.font = self._font(resources, data[args[-2][1]:args[-2][2]].decode('latin-1'))
                g.size = self._nums(data, args[-1:])[0]
            elif op == b'gs' and args:
                try:
                    f = resources['/ExtGState'][data[args[-1][1]:args[-1][2]].decode('latin-1')].get('/Font')
                    if f is not None:
                        g.font, g.size = _Font(f[0]), float(f[1])
                except Exception:
                    pass
            elif op in (b'Tc', b'Tw', b'Tz', b'TL', b'Ts') and args:
                v = self._nums(data, args[-1:])[0]
                if op == b'Tz':
                    g.tz = v / 100
                else:
                    setattr(g, {b'Tc': 'tc', b'Tw': 'tw', b'TL': 'tl', b'Ts': 'rise'}[op], v)
            elif op in (b'Td', b'TD') and len(args) >= 2:
                x, y = self._nums(data, args[-2:])
                if op == b'TD':
                    g.tl = -y
                tm = lm = _mul((1, 0, 0, 1, x, y), lm)
            elif op == b'Tm' and len(args) >= 6:
                tm = lm = self._nums(data, args[-6:])
            elif op == b'T*':
                tm = lm = _mul((1, 0, 0, 1, 0, -g.tl), lm)
            elif op in (b'Tj', b'TJ', b"'", b'"'):
                lead = b''
                if op in (b"'", b'"'):
                    if op == b'"' and len(args) >= 3:
                        g.tw, g.tc = self._nums(data, args[:2])
                        lead = b'%s Tw %s Tc ' % (data[args[0][1]:args[0][2]], data[args[1][1]:args[1][2]])
                    lead += b'T* '
                    tm = lm = _mul((1, 0, 0, 1, 0, -g.tl), lm)
                    args = args[-1:]
                tm, new = self._show(data, args, g, tm)
                if new is not None and self.text:
                    edits.append((start, end, b'%s%s TJ' % (lead, new)))
                    self.removed += 1
                    for mark in marks:
                        self._silence(mark, resources, data, edits)
            elif op in (b'BDC', b'BMC'):
                marks.append([op, args, False])
            elif op == b'EMC':
                if marks:
                    marks.pop()
            elif op == b'Do' and args:
                self._draw(data, args[-1], resources, g, depth, edits)
            elif op == b'BI':
                if self.colour is not None and self._covers_unit(g.ctm):
                    edits.append((start, end, b''))     # small by nature: drop it whole
                    self.removed += 1
            elif self.shapes:
                if op == b'm' and len(args) >= 2:
                    subpaths.append([start, end, [self._nums(data, args[-2:])]])
                elif op == b're' and len(args) >= 4:
                    x, y, w, h = self._nums(data, args[-4:])
                    subpaths.append([start, end, [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]])
                elif op in (b'l', b'c', b'v', b'y') and subpaths:
                    v = self._nums(data, args)
                    subpaths[-1][2] += list(zip(v[::2], v[1::2]))
                    subpaths[-1][1] = end
                elif op == b'h' and subpaths:
                    subpaths[-1][1] = end
                elif op in (b'W', b'W*'):
                    clipping = True
                elif op in (b'f', b'F', b'f*', b'B', b'B*', b'b', b'b*', b'S', b's', b'n'):
                    if op != b'n' and not clipping and subpaths:
                        gone = [p for p in subpaths if self._inside(p[2], g.ctm)]
                        edits += [(p[0], p[1], b'') for p in gone]
                        self.removed += len(gone)
                        if gone and len(gone) == len(subpaths):
                            edits.append((start, end, b'n'))
                    subpaths, clipping = [], False
        if not edits:
            return None
        out, pos = [], 0
        for s, e, new in sorted(edits, key=lambda x: x[:2]):
            if s < pos:
                continue
            out += [data[pos:s], b' ', new, b' ']
            pos = e
        out.append(data[pos:])
        return b''.join(out)

    @staticmethod
    def _nums(data, args):
        return tuple(_number(data[a[1]:a[2]]) if a[0] == 'num' else 0.0 for a in args)

    def _show(self, data, args, g, tm):
        """(text matrix afterwards, the TJ array without the letters under a box
        or None when none are)."""
        if g.font is None:
            g.font = _Font(None)
        size, out, hit = g.size, [], False
        begin = tm
        for a in args:
            if a[0] == 'num':
                n = _number(data[a[1]:a[2]])
                tm = _mul((1, 0, 0, 1, -n / 1000 * size * g.tz, 0), tm)
                out.append(n)
            elif a[0] == 'str':
                run = b''
                for code, w, space in g.font.letters(a[3]):
                    trm = _mul(_mul((size * g.tz, 0, 0, size, 0, g.rise), tm), g.ctm)
                    adv = w * size + g.tc + (g.tw if space else 0.0)
                    if g.font.sure and self.text and self._hits(trm, w):
                        hit = True
                        if run:
                            out.append(run)
                            run = b''
                        out.append(-adv / size * 1000 if size else 0.0)
                    else:
                        run += code
                    tm = _mul((1, 0, 0, 1, adv * g.tz, 0), tm)
                if run:
                    out.append(run)
        if not g.font.sure and self.greedy and self._line_hits(begin, tm, g):
            return tm, b'[]'
        if not hit:
            return tm, None
        return tm, b'[' + b' '.join(
            b'<' + v.hex().encode() + b'>' if isinstance(v, bytes) else b'%.4f' % v
            for v in out) + b']'

    def _line_hits(self, begin, end, g):
        """Letters we cannot place: does the line they are on cross a box?"""
        m = _mul(begin, g.ctm)
        h = abs(g.size)
        for k in range(-200, 2000):
            for y in (.1, .4):
                px, py = _at(m, k * h / 4, y * h)
                if any(a <= px <= c and b <= py <= d for a, b, c, d in self.rects):
                    return True
        return False

    def _silence(self, mark, resources, data, edits):
        """A marked passage can spell its words out again (/ActualText)."""
        if mark[2] or mark[0] != b'BDC' or len(mark[1]) < 2:
            return
        mark[2] = True
        first, last = mark[1][1], mark[1][-1]
        raw = data[first[1]:last[2]]
        if first[0] == 'name':
            try:
                props = resources['/Properties'][raw.decode('latin-1')]
                for k in ('/ActualText', '/Alt', '/E'):
                    if k in props:
                        del props[k]
            except Exception:
                pass
        elif re.search(rb'/(ActualText|Alt|E)\b', raw):
            mcid = re.search(rb'/MCID\s+(\d+)', raw)
            edits.append((first[1], last[2], b'<</MCID %s>>' % mcid.group(1) if mcid else b'<<>>'))

    def _inside(self, pts, ctm):
        """A shape (or one letter drawn as an outline) lies mostly in a box."""
        p = [_at(ctm, x, y) for x, y in pts]
        x1, x2 = min(q[0] for q in p) - .01, max(q[0] for q in p) + .01
        y1, y2 = min(q[1] for q in p) - .01, max(q[1] for q in p) + .01
        area = (x2 - x1) * (y2 - y1)
        need = .25 if self.greedy else .6
        return sum(max(0, min(x2, c) - max(x1, a)) * max(0, min(y2, d) - max(y1, b))
                   for a, b, c, d in self.rects) >= need * area

    def _covers_unit(self, ctm):
        p = [_at(ctm, x, y) for x, y in ((0, 0), (1, 0), (0, 1), (1, 1))]
        x1, x2 = min(q[0] for q in p), max(q[0] for q in p)
        y1, y2 = min(q[1] for q in p), max(q[1] for q in p)
        return any(a < x2 and c > x1 and b < y2 and d > y1 for a, b, c, d in self.rects)

    # -- pictures and forms
    def _draw(self, data, arg, resources, g, depth, edits):
        name = data[arg[1]:arg[2]].decode('latin-1')
        try:
            xobjs = resources['/XObject']
            x = xobjs[name]
        except Exception:
            return
        kind, new = x.get('/Subtype'), None
        if kind == '/Form' and depth < _FORM_DEPTH:
            m = x.get('/Matrix')
            ctm = _mul(tuple(_num(v) for v in m), g.ctm) if m is not None else g.ctm
            own = x.get('/Resources')
            body = self.stream(x.read_bytes(), own if own is not None else resources,
                               ctm, depth + 1, g)
            if body is not None:
                new = self._copy_of(x, body)
        elif kind == '/Image' and self.colour is not None and self._covers_unit(g.ctm):
            new = _painted(self.pdf, x, g.ctm, self.rects, self.colour)
        if new is None:
            self.kept.add(x.objgen)
            return
        i = 0
        while f'/PWe{i}' in xobjs:
            i += 1
        xobjs[f'/PWe{i}'] = new
        self.replaced[x.objgen] = _fingerprint(x)
        self.dicts.append(xobjs)
        edits.append((arg[1], arg[2], b'/PWe%d' % i))

    def _copy_of(self, x, body):
        import pikepdf
        new = pikepdf.Stream(self.pdf, body)
        for k, v in x.items():
            if k not in ('/Length', '/Filter', '/DecodeParms', '/PieceInfo', '/Metadata',
                         '/LastModified', '/OPI'):
                new[k] = v
        return self.pdf.make_indirect(new)

    def forget_originals(self):
        """Take the untouched originals out of the lists that still name them."""
        gone = set(self.replaced) - self.kept
        for d in self.dicts:
            for k in list(d.keys()):
                if d[k].objgen in gone:
                    del d[k]


def _fingerprint(stream):
    """A stretch of the stored bytes, enough to find a copy of it in another page."""
    raw = stream.read_raw_bytes()
    return raw[len(raw) // 3:][:2048] if len(raw) > 64 else b''


# ── Pictures ─────────────────────────────────────────────────────────────────

def _pixel_boxes(ctm, rects, w, h):
    """[(box in pixels, which rect it came from)]"""
    a, b, c, d, e, f = ctm
    det = a * d - b * c
    out = []
    if abs(det) < 1e-9:
        return out
    for i, (x1, y1, x2, y2) in enumerate(rects):
        us, vs = [], []
        for px, py in ((x1, y1), (x2, y1), (x2, y2), (x1, y2)):
            us.append((d * (px - e) - c * (py - f)) / det)
            vs.append((-b * (px - e) + a * (py - f)) / det)
        u1, u2 = max(0, min(us)), min(1, max(us))
        v1, v2 = max(0, min(vs)), min(1, max(vs))
        if u2 <= u1 or v2 <= v1:
            continue
        box = (int(u1 * w), int((1 - v2) * h), min(w, int(u2 * w) + 1), min(h, int((1 - v1) * h) + 1))
        if box[2] > box[0] and box[3] > box[1]:
            out.append((box, i))
    return out


def _picture_pixels(pdf, x, w, h):
    """The picture as pdfium shows it, so any filter and colour space will do."""
    import pikepdf
    import pypdfium2 as pdfium
    one = pikepdf.new()
    copy = one.copy_foreign(x)
    for k in ('/SMask', '/Mask'):
        if k in copy:
            del copy[k]
    one.pages.append(pikepdf.Page(one.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Page, MediaBox=pikepdf.Array([0, 0, w, h]),
        Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(I=copy)),
        Contents=one.make_indirect(pikepdf.Stream(one, b'%d 0 0 %d 0 0 cm /I Do' % (w, h)))))))
    buf = io.BytesIO()
    one.save(buf)
    one.close()
    doc = pdfium.PdfDocument(buf.getvalue())
    try:
        return doc[0].render(scale=1).to_pil().convert('RGB')
    finally:
        doc.close()


def _painted(pdf, x, ctm, rects, colour):
    """A copy of picture *x* with the boxes painted over, or None if no box
    touches it.  One that cannot be read is painted over completely: too much is
    better than a leak."""
    import pikepdf
    from PIL import Image, ImageDraw
    from pdf import compress
    w, h = int(x.get('/Width', 0)), int(x.get('/Height', 0))
    if w <= 0 or h <= 0:
        return None
    boxes = _pixel_boxes(ctm, rects, w, h)
    if not boxes:
        return None
    fills = [tuple(int(round(max(0, min(1, c)) * 255)) for c in one)
             for one in (colour if isinstance(colour, list) else [colour] * len(rects))]
    new = pdf.make_indirect(pikepdf.Stream(pdf, b''))
    for k, v in x.items():
        if k not in ('/Length', '/Filter', '/DecodeParms', '/PieceInfo', '/Metadata', '/OPI', '/Alternates'):
            new[k] = v

    if x.get('/ImageMask') is True or str(x.get('/ImageMask')) == 'True':
        # A stencil: clear the box so that nothing is painted there.
        try:
            invert = _num((x.get('/Decode') or [0, 1])[0]) == 1
            row = (w + 7) // 8
            data = bytearray(x.read_bytes())
            if len(data) < row * h:
                raise ValueError('short stencil')
            for (c1, r1, c2, r2), _i in boxes:
                for r in range(r1, r2):
                    for c in range(c1, c2):
                        bit = 0x80 >> (c & 7)
                        if invert:
                            data[r * row + (c >> 3)] &= ~bit & 255
                        else:
                            data[r * row + (c >> 3)] |= bit
        except Exception as exc:
            logger.warning(f'[erase] stencil not readable, cleared whole: {exc}')
            data = (b'\x00' if invert else b'\xff') * (((w + 7) // 8) * h)
        new.write(zlib.compress(bytes(data), 6), filter=pikepdf.Name('/FlateDecode'))
        return new

    try:
        pil = _picture_pixels(pdf, x, w, h)
        if pil.size != (w, h):
            raise ValueError(f'read {pil.size}, expected {(w, h)}')
        draw = ImageDraw.Draw(pil)
        for (c1, r1, c2, r2), i in boxes:
            draw.rectangle([c1, r1, c2 - 1, r2 - 1], fill=fills[i])
    except Exception as exc:
        logger.warning(f'[erase] picture not readable, painted over whole: {exc}')
        pil = Image.new('RGB', (w, h), fills[boxes[0][1]])
    grey = compress._is_grey(pil)
    if grey:
        pil = pil.convert('L')
    filters = str(x.get('/Filter'))
    g4 = None
    if grey and int(x.get('/BitsPerComponent', 8)) == 1:
        g4 = compress._encode_g4(pil)
    for k in ('/Decode', '/ColorSpace', '/Intent') + (('/Mask',) if isinstance(x.get('/Mask'), pikepdf.Array) else ()):
        if k in new:
            del new[k]
    new.ColorSpace = pikepdf.Name('/DeviceGray' if grey else '/DeviceRGB')
    new.BitsPerComponent = 8
    if g4:
        new.write(g4[0], filter=pikepdf.Name('/CCITTFaxDecode'), decode_parms=pikepdf.Dictionary(
            K=-1, Columns=w, Rows=h, BlackIs1=bool(g4[1])))
        new.BitsPerComponent = 1
    elif 'DCT' in filters or 'JPX' in filters:
        new.write(compress._encode_jpeg(pil, 95), filter=pikepdf.Name('/DCTDecode'))
    else:
        data, parms = compress._flate_up(pil)
        new.write(data, filter=pikepdf.Name('/FlateDecode'), decode_parms=pikepdf.Dictionary(parms))

    # Transparency can trace the shape of what was there.
    for key, opaque in (('/SMask', 255), ('/Mask', 0)):
        m = x.get(key)
        if not isinstance(m, pikepdf.Stream):
            continue
        try:
            mw, mh = int(m.Width), int(m.Height)
            if key == '/Mask':
                new[key] = _painted_mask(pdf, m, _pixel_boxes(ctm, rects, mw, mh), mw, mh)
                continue
            alpha = _picture_pixels(pdf, m, mw, mh).convert('L')
            draw = ImageDraw.Draw(alpha)
            for (c1, r1, c2, r2), _i in _pixel_boxes(ctm, rects, mw, mh):
                draw.rectangle([c1, r1, c2 - 1, r2 - 1], fill=opaque)
            sm = pdf.make_indirect(pikepdf.Stream(pdf, b''))
            sm.Type, sm.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
            sm.Width, sm.Height, sm.BitsPerComponent = mw, mh, 8
            sm.ColorSpace = pikepdf.Name.DeviceGray
            sm.write(zlib.compress(alpha.tobytes(), 6), filter=pikepdf.Name('/FlateDecode'))
            new[key] = sm
        except Exception as exc:
            logger.warning(f'[erase] mask dropped: {exc}')
            if key in new:
                del new[key]
    return new


def _painted_mask(pdf, m, boxes, w, h):
    import pikepdf
    data, row = bytearray(m.read_bytes()), (w + 7) // 8
    show = 1 if _num((m.get('/Decode') or [0, 1])[0]) == 1 else 0
    if len(data) < row * h:
        raise ValueError('short mask')
    for (c1, r1, c2, r2), _i in boxes:
        for r in range(r1, r2):
            for c in range(c1, c2):
                bit = 0x80 >> (c & 7)
                if show:
                    data[r * row + (c >> 3)] |= bit
                else:
                    data[r * row + (c >> 3)] &= ~bit & 255
    new = pdf.make_indirect(pikepdf.Stream(pdf, b''))
    for k, v in m.items():
        if k not in ('/Length', '/Filter', '/DecodeParms'):
            new[k] = v
    new.write(zlib.compress(bytes(data), 6), filter=pikepdf.Name('/FlateDecode'))
    return new


# ── Notes, links and form fields ─────────────────────────────────────────────

_SHAPES = ('/Square', '/Circle', '/Line', '/Polygon', '/PolyLine', '/Ink')


def _touches(box, rects, share):
    """More than *share* of a note's rectangle is under one of the boxes.  Its outer
    point does not count: neighbours often overlap by a hair."""
    x1, x2 = sorted((_num(box[0]), _num(box[2])))
    y1, y2 = sorted((_num(box[1]), _num(box[3])))
    dx, dy = min(1, (x2 - x1) / 4), min(1, (y2 - y1) / 4)
    x1, x2, y1, y2 = x1 + dx, x2 - dx, y1 + dy, y2 - dy
    area = max((x2 - x1) * (y2 - y1), 1e-6)
    return any(max(0, min(x2, c) - max(x1, a)) * max(0, min(y2, d) - max(y1, b)) > share * area
               for a, b, c, d in rects)


def _remove_annotations(page, rects, least):
    """Remove whatever carries text or a link under a box, with its replies.
    A frame drawn round the box is not touched; one mostly inside it is."""
    import pikepdf
    annots = page.obj.get('/Annots')
    if annots is None:
        return 0
    gone, keep = set(), []
    for a in annots:
        try:
            share = .5 if str(a.get('/Subtype')) in _SHAPES else least
            if a.get('/Subtype') != '/Popup' and _touches(a['/Rect'], rects, share):
                gone.add(a.objgen)
        except Exception:
            continue
    if not gone:
        return 0
    n = len(gone)
    for _ in range(8):                              # replies to replies
        before = len(gone)
        for a in annots:
            for k in ('/IRT', '/Parent'):
                p = a.get(k)
                if p is not None and p.objgen in gone and (k == '/IRT' or a.get('/Subtype') == '/Popup'):
                    gone.add(a.objgen)
        if len(gone) == before:
            break
    keep = [a for a in annots if a.objgen not in gone]
    page.obj['/Annots'] = pikepdf.Array(keep)
    return n


# ── The whole page ───────────────────────────────────────────────────────────

class Result:
    """`pdf` the new bytes; `left` the text still readable under a box ('' when
    it worked); `notes` how many comments, links or fields went; `flattened`
    True when the page had to become a picture to be sure; `originals` pieces of
    the pictures that were replaced, to find copies on other pages."""

    def __init__(self, pdf, left='', notes=0, flattened=False, originals=()):
        self.pdf, self.left, self.notes, self.flattened = pdf, left, notes, flattened
        self.originals = set(originals)


def readable_under(pdf_bytes, rects, inset=1.0):
    """The text a reader can still copy from under the boxes."""
    import pypdfium2 as pdfium
    small = [(a + min(inset, (c - a) / 4), b + min(inset, (d - b) / 4),
              c - min(inset, (c - a) / 4), d - min(inset, (d - b) / 4)) for a, b, c, d in rects]
    out = []
    with _NATIVE_LOCK:
        doc = pdfium.PdfDocument(pdf_bytes)
        try:
            tp = doc[0].get_textpage()
            for i in range(tp.count_chars()):
                x1, y1, x2, y2 = tp.get_charbox(i)
                if x2 <= x1 or y2 <= y1:
                    continue
                x, y = (x1 + x2) / 2, (y1 + y2) / 2
                if any(a <= x <= c and b <= y <= d for a, b, c, d in small):
                    ch = tp.get_text_range(i, 1)
                    if ch.strip():
                        out.append(ch)
        finally:
            doc.close()
    return ''.join(out)


def _pass(pdf_bytes, rects, *, text, colour, shapes, notes, greedy, least=.05):
    import pikepdf
    with _NATIVE_LOCK, pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        page = pdf.pages[0]
        res = page.obj.get('/Resources')
        if res is None:
            res = page.obj['/Resources'] = pikepdf.Dictionary()
        contents = page.obj.get('/Contents')
        if isinstance(contents, pikepdf.Array):
            data = b'\n'.join(s.read_bytes() for s in contents if isinstance(s, pikepdf.Stream))
        else:
            data = contents.read_bytes() if isinstance(contents, pikepdf.Stream) else b''
        w = _Walker(pdf, rects, text=text, colour=colour, shapes=shapes, greedy=greedy)
        new = w.stream(data, res, _IDENTITY)
        n = _remove_annotations(page, rects, least) if notes else 0
        if new is None and not n and not notes:
            return pdf_bytes, 0, set()
        if new is not None:
            page.obj['/Contents'] = pdf.make_indirect(pikepdf.Stream(pdf, new))
            w.forget_originals()
        if notes:
            # Private copies of the page that other programs leave behind.
            for k in ('/PieceInfo', '/Metadata', '/Thumb'):
                if k in page.obj:
                    del page.obj[k]
            for k in ('/StructTreeRoot', '/PieceInfo', '/Names', '/Metadata'):
                if k in pdf.Root:
                    del pdf.Root[k]
        buf = io.BytesIO()
        pdf.save(buf)
        return buf.getvalue(), n, {v for v in w.replaced.values() if v}


def erase(pdf_bytes, rects, *, text=True, colour=None, shapes=False, notes=False,
          least=.05):
    """Remove what lies under *rects* [(x1, y1, x2, y2)].

    text    letters whose body is under a box
    colour  (r, g, b) 0-1 to paint pictures with there, or a list with one for
            each box; None leaves pictures alone
    shapes  drawn shapes that are mostly under a box (letters are often outlines)
    notes   comments, links and form fields under a box, when more than *least*
            of them is

    Look at `.left` before saying it is gone."""
    rects = [(min(a, c), min(b, d), max(a, c), max(b, d)) for a, b, c, d in rects]
    if not rects:
        return Result(pdf_bytes)
    kw = dict(text=text, colour=colour, shapes=shapes, notes=notes, least=least)
    out, n, originals = _pass(pdf_bytes, rects, greedy=False, **kw)
    left = readable_under(out, rects) if text else ''
    return Result(out, left, n, originals=originals)


def redact(pdf_bytes, rects):
    """Remove everything under *rects* and paint them black.  Never returns with
    readable text under a box: what cannot be taken out letter by letter goes
    line by line, and failing that the page becomes a picture."""
    rects = [(min(a, c), min(b, d), max(a, c), max(b, d)) for a, b, c, d in rects]
    black = (0.0, 0.0, 0.0)
    r = erase(pdf_bytes, rects, colour=black, shapes=True, notes=True, least=0)
    if r.left:
        logger.info(f'[erase] {len(r.left)} letters left, second pass')
        out, n, more = _pass(r.pdf, rects, greedy=True, text=True, colour=None, shapes=False, notes=True, least=0)
        r = Result(out, readable_under(out, rects), r.notes + n,
                   originals=r.originals | more)
    r.pdf = _black_boxes(r.pdf, rects)
    if r.left:
        logger.warning('[erase] text could not be taken out; the page becomes a picture')
        r = Result(_as_picture(r.pdf), '', r.notes, True, r.originals)
    return r


def _black_boxes(pdf_bytes, rects):
    import pikepdf
    with _NATIVE_LOCK, pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        page = pdf.pages[0]
        ops = b''.join(b'%.3f %.3f %.3f %.3f re f\n' % (a, b, c - a, d - b) for a, b, c, d in rects)
        page.contents_add(pdf.make_stream(b'q\n'), prepend=True)
        page.contents_add(pdf.make_stream(b'\nQ\nq\n0 0 0 rg\n' + ops + b'Q\n'), prepend=False)
        page.contents_coalesce()
        buf = io.BytesIO()
        pdf.save(buf)
        return buf.getvalue()


def _as_picture(pdf_bytes, dpi=200):
    """The page's content as one picture; its notes and fields stay live."""
    import pikepdf
    import pypdfium2 as pdfium
    from pdf import compress
    with _NATIVE_LOCK:
        doc = pdfium.PdfDocument(pdf_bytes)
        try:
            page = doc[0]
            page.set_rotation(0)
            pil = page.render(scale=dpi / 72, may_draw_forms=False, draw_annots=False).to_pil().convert('RGB')
        finally:
            doc.close()
        with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
            page = pdf.pages[0]
            x1, y1, x2, y2 = (float(v) for v in page.cropbox)
            data, parms = compress._flate_up(pil)
            im = pikepdf.Stream(pdf, b'')
            im.write(data, filter=pikepdf.Name('/FlateDecode'), decode_parms=pikepdf.Dictionary(parms))
            im.Type, im.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
            im.Width, im.Height, im.BitsPerComponent = pil.width, pil.height, 8
            im.ColorSpace = pikepdf.Name.DeviceRGB
            page.obj['/Resources'] = pikepdf.Dictionary(XObject=pikepdf.Dictionary(I=pdf.make_indirect(im)))
            page.obj['/Contents'] = pdf.make_indirect(pikepdf.Stream(
                pdf, b'q %.4f 0 0 %.4f %.4f %.4f cm /I Do Q' % (x2 - x1, y2 - y1, x1, y1)))
            buf = io.BytesIO()
            pdf.save(buf)
            return buf.getvalue()


def drop_undrawn(pdf_bytes):
    """Pages split from one file can list every picture in it.  After a redaction
    the untouched original must not come back through a page that never draws it."""
    import pikepdf
    from pdf import compress
    with _NATIVE_LOCK, pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        page = pdf.pages[0]
        _found, unused = compress._collect_images(pikepdf, page)
        if not unused:
            return pdf_bytes
        for k in unused:
            del page.obj['/Resources']['/XObject'][k]
        buf = io.BytesIO()
        pdf.save(buf)
        return buf.getvalue()
