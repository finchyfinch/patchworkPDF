"""Distance and area measurements: the number, its label on the page, and what is
kept on the annotation so the measurement can be moved and measured again.

/PWMeasure [ratio unit]: 1 on paper is `ratio` in reality (a 1:50 plan → 50).
viewer-fill.js _measureLabel words the live preview the same way;
tests/test_measure.py and tests/js/viewer_fill_tools.test.mjs share their cases.
"""
import math

MM_PER_POINT = 25.4 / 72
MM_PER_UNIT = {'mm': 1.0, 'cm': 10.0, 'm': 1000.0, 'in': 25.4, 'ft': 304.8}
KEY = '/PWMeasure'
_SIZE = 9.0


def clean(value):
    """(ratio, unit) from the page's {ratio, unit}, or None."""
    try:
        ratio, unit = float(value['ratio']), str(value['unit'])
    except (KeyError, TypeError, ValueError):
        return None
    if unit not in MM_PER_UNIT or not math.isfinite(ratio) or not 1e-6 <= ratio <= 1e9:
        return None
    return ratio, unit


def label(points, closed, ratio, unit):
    """'12.50 m' along the points, or '3.20 m²' inside them when closed."""
    k = MM_PER_POINT * ratio / MM_PER_UNIT[unit]
    ring = list(zip(points, points[1:] + points[:1]))
    if closed:
        area = abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in ring)) / 2
        return f'{area * k * k:.2f} {unit}\u00b2'
    return f'{sum(math.dist(a, b) for a, b in ring[:-1]) * k:.2f} {unit}'


def anchor(points, closed):
    """Where the label is centred: the middle of the line, or of the shape."""
    if closed:
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        return (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    return (points[0][0] + points[-1][0]) / 2, (points[0][1] + points[-1][1]) / 2


def attach(annot, points, closed, style, ratio, unit, rotate, writer):
    """Draw the measurement with its number and store both.  Returns /Rect."""
    from pypdf.generic import (ArrayObject, DictionaryObject, FloatObject, NameObject,
                               TextStringObject)
    from pdf.annot_appearance import (_generate_vertex_shape_ap, _text_width, _winansi_literal)
    rect = _generate_vertex_shape_ap(annot, closed, points, style, writer)
    text = label(points, closed, ratio, unit)
    w, h = _text_width(text, _SIZE) + 6, _SIZE + 4
    cx, cy = anchor(points, closed)
    turn = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}[rotate % 360]
    c = style.get('border_color') or [1.0, 0.0, 0.0]
    ops = [f'q {turn[0]} {turn[1]} {-turn[1]} {turn[0]} {cx:.3f} {cy:.3f} cm',
           f'1 1 1 rg {-w / 2:.3f} {-h / 2:.3f} {w:.3f} {h:.3f} re f',
           f'BT /F1 {_SIZE} Tf {c[0]:.4f} {c[1]:.4f} {c[2]:.4f} rg '
           f'{3 - w / 2:.3f} {-_SIZE * .34:.3f} Td {_winansi_literal(text)} Tj ET Q']
    if turn[1]:
        w, h = h, w
    rect = [min(rect[0], cx - w / 2), min(rect[1], cy - h / 2),
            max(rect[2], cx + w / 2), max(rect[3], cy + h / 2)]
    form = annot['/AP']['/N'].get_object()
    form.set_data(form.get_data() + ('\n' + '\n'.join(ops)).encode('latin-1'))
    form[NameObject('/BBox')] = ArrayObject([FloatObject(v) for v in rect])
    form[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({
        NameObject('/F1'): DictionaryObject({
            NameObject('/Type'): NameObject('/Font'),
            NameObject('/Subtype'): NameObject('/Type1'),
            NameObject('/BaseFont'): NameObject('/Helvetica'),
            NameObject('/Encoding'): NameObject('/WinAnsiEncoding')})})})
    annot[NameObject(KEY)] = ArrayObject([FloatObject(ratio), TextStringObject(unit)])
    annot[NameObject('/Contents')] = TextStringObject(text)
    return rect


def read(annot):
    """{'ratio', 'unit'} of a measurement of ours, else None."""
    v = annot.get(KEY)
    v = v.get_object() if hasattr(v, 'get_object') else v
    try:
        got = clean({'ratio': v[0], 'unit': v[1]})
    except (TypeError, IndexError, KeyError):
        return None
    return {'ratio': got[0], 'unit': got[1]} if got else None
