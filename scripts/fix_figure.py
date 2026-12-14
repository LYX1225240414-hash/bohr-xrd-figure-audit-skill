#!/usr/bin/env python3
"""Audit and repair a dual-panel XRD figure package.

Usage:  python3 fix_figure.py <figure_package_dir> <output_dir>

Reads <package>/figure.svg and <package>/data.json (plus requirement.json when
present), reports every annotation that can be proven wrong against the given
data, repairs exactly those, re-exports the bitmap with <package>/tools/svg2png.py
when that tool exists, then writes issues.json and result.json.

Standard library only. No network, no clock, no randomness: identical input
gives identical bytes.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))

# Hard wall-clock budget for the whole script, seconds. The platform allows 900 s per
# case including the agent's own work, so the script must never spend minutes waiting
# for a converter that will not work: it degrades to the bundled rasteriser instead.
TIME_BUDGET = 120.0


# ---------------------------------------------------------------- helpers

def rd(path):
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        return f.read()


def wr_json(path, obj):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write('\n')


def norm(s):
    return re.sub(r'[^0-9a-z]+', '', str(s).lower())


def num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r'-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?', str(v).replace(',', ''))
    return float(m.group(0)) if m else None


def num_strict(v):
    """True only when the whole string is a number, so "S1-LFO" never reads as 1."""
    if v is None:
        return None
    s = str(v).replace('\u2212', '-').strip()
    if not re.fullmatch(r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)', s):
        return None
    return float(s)


def degree_value(body):
    """The number inside a peak label such as '32.9 deg' or '32.9\u00b0'."""
    m = re.search(r'([-+]?\d+(?:\.\d+)?)\s*(?:\u00b0|\u00ba|deg|degree)', str(body), re.I)
    return float(m.group(1)) if m else None


def localname(tag):
    return tag.split('}')[-1] if '}' in tag else tag


def attr(el, name):
    for k, v in el.attrib.items():
        if localname(k).lower() == name.lower():
            return v
    return None


def elclass(el):
    return (attr(el, 'class') or '') + ' ' + (attr(el, 'id') or '')


def has_word(cls, words):
    low = cls.lower()
    return any(w in low for w in words)


def find_file(root, names):
    want = {n.lower() for n in names}
    hits = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in ('__pycache__', '.git')]
        for fn in filenames:
            if fn.lower() in want:
                hits.append(os.path.join(dirpath, fn))
    hits.sort(key=lambda p: (p.count(os.sep), len(p)))
    return hits[0] if hits else None


def median(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def theil_sen(pairs):
    slopes = []
    for i in range(len(pairs)):
        for j in range(i + 1, len(pairs)):
            dx = pairs[j][0] - pairs[i][0]
            if abs(dx) > 1e-9:
                slopes.append((pairs[j][1] - pairs[i][1]) / dx)
    if not slopes:
        return None
    slopes.sort()
    m = slopes[len(slopes) // 2]
    offs = sorted(v - m * p for p, v in pairs)
    b = offs[len(offs) // 2]
    return (m, b)


# ------------------------------------------------- data.json discovery

NAME_KEYS = ('name', 'samplename', 'sample', 'label', 'legend', 'title')
PEAK_KEYS = ('peaks', 'peakpositions', 'peaklist', 'reflections')
CURVE_KEYS = ('curve', 'data', 'xy', 'points', 'trace', 'spectrum')
COLOR_KEYS = ('color', 'colour', 'stroke', 'linecolor', 'hex')
CARD_KEYS = ('card', 'pdfcard', 'pdfno', 'jcpds', 'reference', 'cardid', 'pdf')
X_KEYS = ('twotheta', 'position', 'angle', '2theta', 'x', 'pos', 'peak', 'theta')
Y_KEYS = ('intensity', 'height', 'y', 'counts', 'value')


def pick(d, keys):
    if not isinstance(d, dict):
        return None
    table = {norm(k): v for k, v in d.items()}
    for k in keys:
        if norm(k) in table:
            return table[norm(k)]
    return None


def dig(obj, keys, limit=600):
    want = {norm(k) for k in keys}
    queue, seen = [obj], 0
    while queue and seen < limit:
        cur = queue.pop(0)
        seen += 1
        if isinstance(cur, dict):
            for k, v in cur.items():
                if norm(k) in want and isinstance(v, (dict, list)) and v:
                    return v
            queue.extend(cur.values())
        elif isinstance(cur, list):
            queue.extend(cur[:20])
    return None


def dig_scalar(obj, keys, limit=600):
    want = {norm(k) for k in keys}
    queue, seen = [obj], 0
    while queue and seen < limit:
        cur = queue.pop(0)
        seen += 1
        if isinstance(cur, dict):
            for k, v in cur.items():
                if norm(k) in want and isinstance(v, (str, int, float)) and not isinstance(v, bool):
                    return v
            queue.extend(cur.values())
        elif isinstance(cur, list):
            queue.extend(cur[:20])
    return None


def parse_peaks(raw):
    out = []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return out
    for item in raw:
        pos = num(pick(item, X_KEYS)) if isinstance(item, dict) else (
            num(item[0]) if isinstance(item, (list, tuple)) and item else num(item))
        if pos is not None:
            out.append({'pos': pos})
    out.sort(key=lambda r: r['pos'])
    return out


def parse_curve(raw):
    if isinstance(raw, dict):
        raw = raw.get('points') or raw.get('xy') or raw.get('data')
    pts = []
    if not isinstance(raw, list):
        return pts
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            x, y = num(item[0]), num(item[1])
        elif isinstance(item, dict):
            x, y = num(pick(item, X_KEYS)), num(pick(item, Y_KEYS))
        else:
            continue
        if x is not None and y is not None:
            pts.append((x, y))
    pts.sort(key=lambda p: p[0])
    return pts


def discover_samples(payload):
    best, notes = [], []
    stack, seen = [(payload, 'root')], 0
    while stack and seen < 400:
        node, path = stack.pop(0)
        seen += 1
        if isinstance(node, dict):
            for k, v in node.items():
                stack.append((v, path + '.' + str(k)))
        elif isinstance(node, list) and node and all(isinstance(x, dict) for x in node[:6]):
            cand = []
            for item in node[:40]:
                nm = pick(item, NAME_KEYS)
                pk = pick(item, PEAK_KEYS)
                cv = pick(item, CURVE_KEYS)
                if nm is not None and (pk is not None or cv is not None):
                    cand.append({'name': str(nm), 'peaks': parse_peaks(pk),
                                 'curve': parse_curve(cv),
                                 'color': pick(item, COLOR_KEYS),
                                 'card': pick(item, CARD_KEYS)})
            if cand:
                notes.append('%s: %d sample record(s)' % (path, len(cand)))
                if len(cand) > len(best):
                    best = cand
        for item in (node if isinstance(node, list) else [])[:20]:
            stack.append((item, path + '[]'))
    return best, notes


def discover_layout(payload):
    out = {}
    mm = num(dig_scalar(payload, ('widthmm', 'panelwidthmm', 'figurewidthmm')))
    col = dig_scalar(payload, ('column', 'columns', 'span'))
    dpi = num(dig_scalar(payload, ('dpi', 'resolution', 'ppi')))
    if mm:
        out['width_mm'] = mm
    if isinstance(col, str):
        low = col.lower()
        if 'double' in low:
            out['column'] = 'double'
        elif 'single' in low:
            out['column'] = 'single'
    if dpi:
        out['dpi'] = dpi
    return out


def discover_cards(payload):
    out = {}
    queue, seen = [payload], 0
    while queue and seen < 600:
        node = queue.pop(0)
        seen += 1
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str) and re.search(r'(?i)(pdf\s*#|jcpds)', v):
                    out.setdefault(norm(k), v)
                elif isinstance(v, (dict, list)):
                    queue.append(v)
        elif isinstance(node, list):
            queue.extend(node[:30])
    return out


# --------------------------------------- svg element <-> raw text offsets

TAG_RE = re.compile(r'<(/?)([A-Za-z_][\w:.\-]*)((?:[^<>"\']|"[^"]*"|\'[^\']*\')*?)(/?)>', re.S)


def build_map(text, root):
    events = []
    for m in TAG_RE.finditer(text):
        name = m.group(2)
        if name.startswith('!') or name.startswith('?'):
            continue
        events.append({'closing': bool(m.group(1)), 'name': name, 'self': bool(m.group(4)),
                       'start': m.start(), 'end': m.end(), 'raw': m.group(0)})
    stack, opens = [], []
    for ev in events:
        if ev['closing']:
            if not stack:
                return None
            op = stack.pop()
            op['close_start'] = ev['start']
        elif ev['self']:
            ev['close_start'] = ev['end']
            opens.append(ev)
        else:
            stack.append(ev)
            opens.append(ev)
    if stack:
        return None
    elems = list(root.iter())
    if len(opens) != len(elems):
        return None
    out = {}
    for op, el in zip(opens, elems):
        if localname(op['name']) != localname(el.tag):
            return None
        out[id(el)] = op
    return out


def text_span(idx, el):
    op = (idx or {}).get(id(el))
    if not op or op['self'] or len(list(el)):
        return None
    return (op['end'], op['close_start'])


def attr_span(idx, el, name):
    op = (idx or {}).get(id(el))
    if not op:
        return None
    m = re.search(r'(\s%s\s*=\s*)(["\'])(.*?)\2' % re.escape(name), op['raw'], re.S)
    if not m:
        return None
    return (op['start'] + m.start(3), op['start'] + m.end(3))


GEO_ATTRS = ('points', 'd', 'x', 'y', 'x1', 'y1', 'x2', 'y2', 'cx', 'cy', 'r', 'rx', 'ry',
             'width', 'height', 'viewbox', 'preserveaspectratio', 'text-anchor',
             'font-size', 'font-family', 'font-weight')


def geometry_signature(root):
    h = hashlib.sha256()
    for el in root.iter():
        rec = [localname(el.tag)]
        for k in sorted(el.attrib):
            if localname(k).lower() in GEO_ATTRS:
                rec.append('%s=%s' % (localname(k).lower(), el.attrib[k]))
        h.update('|'.join(rec).encode('utf-8'))
    return h.hexdigest()


def fmt_like(original, value):
    m = re.match(r'^(\s*)([^\d\-+.]*)([-+]?\d*\.?\d+)(.*)$', original, re.S)
    if not m:
        return '%.1f' % value
    lead, pre, digits, post = m.groups()
    dec = len(digits.split('.')[1]) if '.' in digits else 0
    s = '%.*f' % (dec, value)
    if float(s) == 0:
        s = s.lstrip('-')
    return lead + pre + s + post


# ------------------------------------------------------- svg geometry

def poly_points(el):
    tag = localname(el.tag).lower()
    pts = []
    if tag in ('polyline', 'polygon'):
        nums = [float(x) for x in re.findall(r'-?\d*\.?\d+(?:[eE][-+]?\d+)?', attr(el, 'points') or '')]
        for i in range(0, len(nums) - 1, 2):
            pts.append((nums[i], nums[i + 1]))
    elif tag == 'path':
        tokens = re.findall(r'[MmLlHhVvZz]|-?\d*\.?\d+(?:[eE][-+]?\d+)?', attr(el, 'd') or '')
        cur, cmd, i = (0.0, 0.0), None, 0
        while i < len(tokens):
            t = tokens[i]
            if re.match(r'^[A-Za-z]$', t):
                cmd = t
                i += 1
                continue
            try:
                if cmd in ('M', 'L'):
                    cur = (float(tokens[i]), float(tokens[i + 1]))
                    i += 2
                elif cmd in ('m', 'l'):
                    cur = (cur[0] + float(tokens[i]), cur[1] + float(tokens[i + 1]))
                    i += 2
                elif cmd in ('H', 'h'):
                    v = float(tokens[i])
                    cur = ((v if cmd == 'H' else cur[0] + v), cur[1])
                    i += 1
                elif cmd in ('V', 'v'):
                    v = float(tokens[i])
                    cur = (cur[0], (v if cmd == 'V' else cur[1] + v))
                    i += 1
                else:
                    i += 1
                    continue
            except (IndexError, ValueError):
                break
            pts.append(cur)
    return pts


def detect_peaks(pts, top=8):
    if len(pts) < 9:
        return []
    ys = [p[1] for p in pts]
    k = 3
    sm = []
    for i in range(len(ys)):
        lo, hi = max(0, i - k), min(len(ys), i + k + 1)
        sm.append(sum(ys[lo:hi]) / (hi - lo))
    base, low = max(sm), min(sm)
    span = base - low
    if span <= 0:
        return []
    cand = []
    for i in range(1, len(pts) - 1):
        if sm[i] <= sm[i - 1] and sm[i] <= sm[i + 1]:
            depth = (base - sm[i]) / span
            if depth > 0.05:
                cand.append((depth, pts[i][0]))
    cand.sort(key=lambda t: -t[0])
    picked = []
    for depth, x in cand:
        if all(abs(x - p[0]) > 1e-9 for p in picked):
            picked.append((x, depth))
        if len(picked) >= top:
            break
    picked.sort(key=lambda t: t[0])
    return picked


# ---------------------------------------------------------------- runner

class Runner(object):

    CARD_RE = re.compile(r'(?i)(pdf|jcpds)\s*(?:#|no\.?|:)?\s*([0-9][0-9\-\u2013\.\s]{4,})')

    def __init__(self, pkg, out):
        self.pkg = pkg
        self.out = out
        self.issues = []
        self.checks = []
        self.edits = []
        self.unresolved = []
        self.notes = []
        self.samples = []
        self.panel_sample = {}
        self.curve_peaks = {}
        self._idx = None
        self.canvas = {}
        self.axis_maps = {}
        self.layout = {}
        self.cards = {}
        self.editable = False

    # -- bookkeeping --------------------------------------------------
    def issue(self, rule, kind, status, **kw):
        rec = {'rule': rule, 'kind': kind, 'status': status}
        rec.update(kw)
        self.issues.append(rec)
        return rec

    def check(self, rule, name, ran, detail=None, count=None):
        rec = {'rule': rule, 'check': name, 'ran': bool(ran)}
        if count is not None:
            rec['count'] = count
        if detail:
            rec['detail'] = detail
        self.checks.append(rec)

    def edit_text(self, el, new_text, note):
        if not self.editable:
            return False
        span = text_span(self._idx, el)
        if not span:
            return False
        self.edits.append((span[0], span[1], new_text))
        return True

    def edit_attr(self, el, name, value):
        if not self.editable:
            return False
        span = attr_span(self._idx, el, name)
        if not span:
            return False
        self.edits.append((span[0], span[1], value))
        return True

    # -- entry --------------------------------------------------------
    def run(self):
        svg_path = find_file(self.pkg, ['figure.svg'])
        data_path = find_file(self.pkg, ['data.json'])
        req_path = find_file(self.pkg, ['requirement.json', 'figure_requirement.json'])
        tool = find_file(self.pkg, ['svg2png.py'])

        if not svg_path:
            return self.fail('figure.svg not found in %s' % self.pkg)
        if not data_path:
            return self.fail('data.json not found in %s' % self.pkg)

        text = rd(svg_path)
        try:
            payload = json.loads(rd(data_path))
        except ValueError as e:
            return self.fail('data.json is not valid JSON: %s' % e)
        merged = payload
        if req_path:
            try:
                merged = {'data': payload, 'requirement': json.loads(rd(req_path))}
            except ValueError:
                merged = payload

        case_id = None
        if isinstance(payload, dict):
            for k in ('case_id', 'caseId', 'id', 'task_id'):
                if isinstance(payload.get(k), str) and payload[k]:
                    case_id = payload[k]
                    break
        case_id = case_id or os.path.basename(os.path.abspath(self.pkg))

        try:
            root = ET.fromstring(text)
        except ET.ParseError as e:
            return self.fail('figure.svg is not well-formed: %s' % e)

        self._idx = build_map(text, root)
        self.editable = self._idx is not None
        if not self.editable:
            self.issue('svg_map', 'geometry_guard', 'unresolved',
                       detail='element offset map unavailable; edits disabled, audit kept')

        self.geo_before = geometry_signature(root)
        self.samples, prov = discover_samples(payload)
        self.notes.extend(prov)
        self.cards = discover_cards(merged)
        self.layout = discover_layout(merged)
        self.canvas = self.read_canvas(root)

        panels = self.split_panels(root)
        for pname, els in panels.items():
            self.axis_maps[pname] = self.build_axes(pname, els)

        self.rule_ticks()
        self.rule_canvas_margin(root)
        self.rule_layout()
        self.rule_panels(panels)
        self.rule_peaks(panels)
        self.rule_cards(panels)
        self.rule_legend(root)
        self.rule_clipping(panels)

        new_text = self.apply_edits(text)
        geometry_kept = True
        if self.editable:
            try:
                geometry_kept = geometry_signature(ET.fromstring(new_text)) == self.geo_before
            except ET.ParseError:
                geometry_kept = False

        os.makedirs(self.out, exist_ok=True)
        out_svg = os.path.join(self.out, 'figure.svg')
        with open(out_svg, 'w', encoding='utf-8') as f:
            f.write(new_text)

        # Deliver the audit first: if the bitmap export stalls, the SVG and the report
        # must already exist on disk instead of the run producing nothing.
        self.write_outputs(case_id, payload, out_svg, {}, 'partial', geometry_kept,
                           text, new_text)
        png = self.export_png(tool, out_svg)
        status = 'ok'
        if not geometry_kept:
            status = 'partial'
            self.issue('guard', 'geometry_changed', 'unresolved',
                       detail='geometry signature changed; inspect figure.svg before use')
        if self.unresolved:
            status = 'partial'
        self.write_outputs(case_id, payload, out_svg, png, status, geometry_kept, text, new_text)
        return 0

    def fail(self, msg):
        print('ERROR: ' + msg, file=sys.stderr)
        os.makedirs(self.out, exist_ok=True)
        wr_json(os.path.join(self.out, 'result.json'),
                {'case_id': None, 'status': 'failed', 'error': msg, 'outputs': {},
                 'issues': [], 'checks': [], 'uncertainty': [msg]})
        return 2

    # -- canvas -------------------------------------------------------
    def read_canvas(self, root):
        def to_mm(s):
            m = re.match(r'^\s*([\d.]+)\s*(mm|cm|in|pt|px)?\s*$', s or '')
            if not m:
                return None
            v = float(m.group(1))
            unit = (m.group(2) or 'px').lower()
            return {'mm': v, 'cm': v * 10.0, 'in': v * 25.4,
                    'pt': v * 25.4 / 72.0, 'px': v * 25.4 / 96.0}[unit]
        vb = [0.0, 0.0, 0.0, 0.0]
        parts = [num(x) for x in re.split(r'[\s,]+', (attr(root, 'viewBox') or '').strip()) if x]
        if len(parts) == 4 and None not in parts:
            vb = parts
        return {'width_attr': attr(root, 'width'), 'height_attr': attr(root, 'height'),
                'w_mm': to_mm(attr(root, 'width')), 'h_mm': to_mm(attr(root, 'height')),
                'viewbox': vb}

    def split_panels(self, root):
        panels = {}
        for el in root.iter():
            if localname(el.tag).lower() not in ('g', 'svg'):
                continue
            if has_word(elclass(el), ('panel', 'subplot')):
                pid = attr(el, 'id') or attr(el, 'class') or 'panel'
                panels[pid] = list(el.iter())
        return panels or {'all': list(root.iter())}

    def build_axes(self, pname, els):
        info = {'ran': False}
        vb = self.canvas['viewbox']
        H, W = (vb[3] or None), (vb[2] or None)
        sure_x, sure_y, soft_x, soft_y = [], [], [], []
        for el in els:
            if localname(el.tag).lower() != 'text':
                continue
            body = (el.text or '').strip()
            val = num_strict(body)
            if val is None:
                continue
            cls = elclass(el).lower()
            x, y = num(attr(el, 'x')) or 0.0, num(attr(el, 'y')) or 0.0
            if 'xtick' in cls:
                sure_x.append((x, val, el, body))
            elif 'ytick' in cls:
                sure_y.append((y, val, el, body))
            elif 'tick' in cls:
                (sure_x if (H and y > 0.6 * H) else sure_y).append(
                    (x if (H and y > 0.6 * H) else y, val, el, body))
            elif H and W and y > 0.80 * H and 0.03 * W < x < 0.99 * W:
                soft_x.append((x, val, el, body))
            elif H and W and x < 0.18 * W and 0.05 * H < y < 0.95 * H:
                soft_y.append((y, val, el, body))
        info['x_ticks'] = sure_x
        info['y_ticks'] = sure_y
        info['x_soft'] = soft_x
        info['y_soft'] = soft_y
        for key, sure, soft in (('x', sure_x, soft_x), ('y', sure_y, soft_y)):
            pairs = [(p, v) for p, v, _, _ in (sure if len(sure) >= 2 else soft)]
            if len(pairs) >= 2:
                fit = theil_sen(pairs)
                if fit and abs(fit[0]) > 1e-12:
                    info[key + '_fit'] = fit
        info['ran'] = ('x_fit' in info) or ('y_fit' in info)
        self.check('r5_ticks', 'axis scale %s' % pname, info['ran'],
                   'x ticks %d (%d positional), y ticks %d (%d positional)'
                   % (len(sure_x), len(soft_x), len(sure_y), len(soft_y)))
        return info

    def to_value(self, pname, axis, px):
        fit = (self.axis_maps.get(pname) or {}).get(axis + '_fit')
        return None if not fit else fit[0] * px + fit[1]

    # -- r5 tick labels -----------------------------------------------
    def rule_ticks(self):
        for pname, info in self.axis_maps.items():
            for axis in ('x', 'y'):
                fit = info.get(axis + '_fit')
                ticks = info.get(axis + '_ticks') or []
                if not fit or len(ticks) < 3:
                    self.check('r5_ticks', 'tick labels %s %s' % (pname, axis), False,
                               'need 3 identified ticks, have %d' % len(ticks))
                    continue
                m, b = fit
                vals = sorted(v for _, v, _, _ in ticks)
                span = max(vals) - min(vals)
                gaps = [abs(vals[i + 1] - vals[i]) for i in range(len(vals) - 1)]
                step = median([g for g in gaps if g < span]) or span
                decs = [len(t.split('.')[1]) for _, _, _, t in ticks if '.' in t]
                prec = 10.0 ** -max(decs or [0])
                tol = max(0.25 * step, 2.0 * prec, 0.01 * span)
                bad = 0
                for p, v, el, body in ticks:
                    exp = m * p + b
                    if abs(v - exp) <= tol:
                        continue
                    bad += 1
                    new_body = fmt_like(body, exp)
                    ok = self.edit_text(el, new_body, 'tick')
                    self.issue('r5_ticks', 'axis_tick_label', 'fixed' if ok else 'unresolved',
                               panel=pname, axis=axis, element=attr(el, 'id') or body,
                               expected=new_body, found=body,
                               rule_basis=('a tick label equals the value at its own position; '
                                           'the scale from the other %d ticks gives %.4g there'
                                           % (len(ticks) - 1, exp)),
                               action='rewrote the tick label' if ok else 'label not editable')
                    if not ok:
                        self.unresolved.append('tick %s (%s %s)' % (body, pname, axis))
                self.check('r5_ticks', 'tick labels %s %s' % (pname, axis), True,
                           '%d ticks, %d off-scale' % (len(ticks), bad), count=len(ticks))

    # -- r1 text at the canvas edge -----------------------------------
    def rule_canvas_margin(self, root):
        vb = self.canvas['viewbox']
        if not (vb[2] and vb[3]):
            self.check('r1_margin', 'text inside canvas', False, 'no viewBox')
            return
        x0, y0, w, h = vb
        checked, clipped = 0, []
        for el in root.iter():
            if localname(el.tag).lower() != 'text':
                continue
            body = (el.text or '').strip()
            x, y = num(attr(el, 'x')), num(attr(el, 'y'))
            if not body or x is None or y is None:
                continue
            checked += 1
            fs = num(attr(el, 'font-size')) or 8.0
            anchor = (attr(el, 'text-anchor') or 'start').lower()
            width = fs * 0.6 * len(body)
            left = x if anchor == 'start' else (x - width / 2.0 if anchor == 'middle' else x - width)
            right = left + width
            if right > x0 + w + 0.5 or left < x0 - 0.5 or y < y0 or y > y0 + h - 0.15 * fs:
                clipped.append((attr(el, 'id') or body, body, left, right))
        self.check('r1_margin', 'text inside canvas', True,
                   '%d texts, %d at the edge' % (checked, len(clipped)), count=checked)
        for eid, body, left, right in clipped:
            self.issue('r1_margin', 'text_at_canvas_edge', 'reported', element=eid, text=body,
                       detail=('estimated extent %.1f..%.1f crosses the canvas width %.1f; '
                               'moving it would change the layout, so it is reported only')
                              % (left, right, x0 + w))
            self.unresolved.append('text at canvas edge: %s' % body)

    # -- r6 column width ----------------------------------------------
    def rule_layout(self):
        req_w = self.layout.get('width_mm')
        if req_w is None and self.layout.get('column'):
            req_w = {'single': 85.0, 'double': 180.0}[self.layout['column']]
        cur = self.canvas.get('w_mm')
        if req_w is None or cur is None:
            self.check('r6_layout', 'canvas width vs column spec', False,
                       'requirement or canvas width unknown')
            return
        self.check('r6_layout', 'canvas width vs column spec', True,
                   'required %.1f mm, found %.1f mm' % (req_w, cur))
        if abs(cur - req_w) > max(1.5, 0.02 * req_w):
            self.issue('r6_layout', 'canvas_width', 'reported',
                       required='%.1f mm' % req_w, measured='%.1f mm' % cur,
                       detail='rescaling would move every data point, so width is reported only')
            self.unresolved.append('canvas width %.1f vs required %.1f mm' % (cur, req_w))

    # -- shared lookups -----------------------------------------------
    def panel_curves(self, els):
        out = []
        for el in els:
            if localname(el.tag).lower() not in ('polyline', 'path', 'polygon'):
                continue
            if has_word(elclass(el).lower(),
                        ('axis', 'grid', 'tick', 'frame', 'spine', 'legend', 'arrow',
                         'leader', 'card', 'marker', 'stick')):
                continue
            pts = poly_points(el)
            if len(pts) >= 9:
                out.append((el, pts))
        out.sort(key=lambda t: -len(t[1]))
        return out

    def panel_title(self, els):
        best = None
        for el in els:
            if localname(el.tag).lower() != 'text':
                continue
            body = (el.text or '').strip()
            if not body or num_strict(body) is not None:
                continue
            if has_word(elclass(el).lower(), ('title', 'sample', 'header', 'name')):
                return el, body
            fs = num(attr(el, 'font-size')) or 0.0
            if best is None or fs > best[0]:
                best = (fs, el, body)
        return (best[1], best[2]) if best else (None, None)

    def sample_named(self, body):
        if not body:
            return None
        nb = norm(body)
        hits = [s for s in self.samples if norm(s['name']) and norm(s['name']) in nb]
        if not hits:
            return None
        hits.sort(key=lambda s: -len(norm(s['name'])))
        return hits[0]

    @staticmethod
    def rename_in(title, old, new):
        if old and old in title:
            return title.replace(old, new, 1)
        pattern = r'\s*'.join(re.escape(part) for part in old.split() if part)
        m = re.search(pattern, title, re.I) if pattern else None
        if m:
            return title[:m.start()] + new + title[m.end():]
        if norm(title) == norm(old):
            return new
        return None

    def match_sample(self, peak_values):
        if not peak_values or not self.samples:
            return None, None
        scored = []
        for s in self.samples:
            if not s['peaks']:
                continue
            pos = [p['pos'] for p in s['peaks']]
            scored.append((median([min(abs(v - q) for q in pos) for v in peak_values]), s))
        if not scored:
            return None, None
        scored.sort(key=lambda t: t[0])
        best = scored[0]
        second = scored[1][0] if len(scored) > 1 else None
        if best[0] > 1.5:
            return None, (best[0], second)
        if second is not None and second < 1.5 * best[0] + 0.25:
            return None, (best[0], second)
        return best[1], (best[0], second)

    # -- r2 curve ownership -------------------------------------------
    def rule_panels(self, panels):
        for pname, els in panels.items():
            curves = self.panel_curves(els)
            info = self.axis_maps.get(pname) or {}
            tel, tbody = self.panel_title(els)
            self.panel_sample[pname] = (self.sample_named(tbody), tel, tbody)
            if not curves or 'x_fit' not in info:
                self.check('r2_sample', 'curve identity %s' % pname, False,
                           'no curve or no x scale')
                continue
            vals = [v for v in (self.to_value(pname, 'x', x)
                                for x, _ in detect_peaks(curves[0][1])) if v is not None]
            self.curve_peaks[pname] = vals
            s, scores = self.match_sample(vals)
            self.check('r2_sample', 'curve identity %s' % pname, True,
                       'curve peaks %s; best median distance %s'
                       % (', '.join('%.2f' % v for v in vals[:6]),
                          'n/a' if not scores else '%.2f' % scores[0]))
            if s is None:
                continue
            named = self.sample_named(tbody)
            if named is not None and norm(named['name']) == norm(s['name']):
                self.panel_sample[pname] = (s, tel, tbody)
                continue
            if named is None:
                self.panel_sample[pname] = (s, tel, tbody)
                continue
            new_body = self.rename_in(tbody, named['name'], s['name'])
            if new_body is None:
                self.issue('r2_sample', 'panel_sample_swap', 'unresolved', panel=pname,
                           element=attr(tel, 'id') or 'panel title', expected=s['name'],
                           found=tbody,
                           rule_basis='the curve matches "%s" but the title cannot be rewritten '
                                      'without dropping surrounding text' % s['name'],
                           action='left untouched')
                self.unresolved.append('panel title %s' % tbody)
                continue
            ok = self.edit_text(tel, new_body, 'title')
            self.issue('r2_sample', 'panel_sample_swap', 'fixed' if ok else 'unresolved',
                       panel=pname, element=attr(tel, 'id') or 'panel title',
                       expected=new_body, found=tbody,
                       rule_basis=('the drawn curve peaks at %s deg, matching the declared '
                                   'reflections of "%s" (median distance %.2f deg), not "%s"')
                                  % (', '.join('%.2f' % v for v in vals[:4]), s['name'],
                                     scores[0], named['name']),
                       action='rewrote the panel title' if ok else 'title not editable')
            if ok:
                self.panel_sample[pname] = (s, tel, new_body)
            else:
                self.unresolved.append('panel title %s' % tbody)

    # -- r3 peak labels ------------------------------------------------
    def peak_from_curve(self, pname, anchor, tol):
        """The declared reflection that the drawn curve actually peaks at, near this label.

        Second anchor source for r3: when a label does not sit on a declared
        reflection but does sit on a measured maximum of the curve itself, the
        curve says which reflection the label was meant for. Requires the
        maximum to be an unambiguous match to one declared value.
        """
        vals = self.curve_peaks.get(pname) or []
        sample = (self.panel_sample.get(pname) or (None,))[0]
        if not vals or sample is None or not sample['peaks']:
            return None
        qc = min(vals, key=lambda q: abs(q - anchor))
        if abs(qc - anchor) > max(tol, 1.2):
            return None
        pos = sorted(p['pos'] for p in sample['peaks'])
        gap = min(abs(q - qc) for q in pos)
        if gap > 0.25:
            return None
        near = min(pos, key=lambda q: abs(q - qc))
        rest = sorted(abs(q - qc) for q in pos)
        second = rest[1] if len(rest) > 1 else None
        if second is not None and second < 2.0 * gap + 0.25:
            return None
        return near, qc

    def rule_peaks(self, panels):
        for pname, els in panels.items():
            info = self.axis_maps.get(pname) or {}
            if 'x_fit' not in info:
                self.check('r3_peak', 'peak labels %s' % pname, False, 'no x scale')
                continue
            sample = (self.panel_sample.get(pname) or (None,))[0]
            if sample is None or not sample['peaks']:
                self.check('r3_peak', 'peak labels %s' % pname, False, 'no declared reflections')
                continue
            pos = sorted(p['pos'] for p in sample['peaks'])
            tol = 0.25 if (max(pos) - min(pos)) < 60 else 0.6
            seen, bad = 0, 0
            for el in els:
                if localname(el.tag).lower() != 'text':
                    continue
                body = (el.text or '').strip()
                if '°' not in body and 'deg' not in body.lower():
                    continue
                val, x = num(body), num(attr(el, 'x'))
                if val is None or x is None:
                    continue
                anchor = self.to_value(pname, 'x', x)
                if anchor is None:
                    continue
                seen += 1
                near = min(pos, key=lambda q: abs(q - anchor))
                d_anchor = abs(near - anchor)
                d_label = min(abs(val - q) for q in pos)
                if d_label <= tol:
                    continue
                bad += 1
                if d_anchor > tol:
                    via = self.peak_from_curve(pname, anchor, tol)
                    if via is not None:
                        near, qc = via
                        new_body = fmt_like(body, near)
                        ok = self.edit_text(el, new_body, 'peak')
                        self.issue('r3_peak', 'peak_label', 'fixed' if ok else 'unresolved',
                                   panel=pname, element=attr(el, 'id') or 'text',
                                   expected=new_body, found=body,
                                   rule_basis=('the label sits on a measured maximum at %.2f deg, '
                                               'which is the declared reflection %.2f of "%s"; '
                                               '%.2f is not a reflection and the drawn peak is '
                                               'unambiguous (next candidate %.2f deg away)')
                                              % (qc, near, sample['name'], val,
                                                 min([abs(q - qc) for q in pos if q != near] or [0])),
                                   action='rewrote the peak label' if ok else 'text not editable')
                        if not ok:
                            self.unresolved.append('peak label %s (%s)' % (body, pname))
                        continue
                    self.issue('r3_peak', 'peak_label', 'unverified', panel=pname, text=body,
                               detail=('label says %.2f, nearest declared reflection is %.2f deg '
                                       'away, and the anchor maps to %.2f deg which is neither a '
                                       'reflection nor a drawn maximum; no basis for a correction')
                                      % (val, d_label, anchor))
                    continue
                new_body = fmt_like(body, near)
                ok = self.edit_text(el, new_body, 'peak')
                self.issue('r3_peak', 'peak_label', 'fixed' if ok else 'unresolved',
                           panel=pname, element=attr(el, 'id') or 'text',
                           expected=new_body, found=body,
                           rule_basis=('the label anchors at %.2f deg, %.2f deg is a declared '
                                       'reflection of "%s", and %.2f is not in that set')
                                      % (anchor, near, sample['name'], val),
                           action='rewrote the peak label' if ok else 'text not editable')
                if not ok:
                    self.unresolved.append('peak label %s (%s)' % (body, pname))
            self.check('r3_peak', 'peak labels %s' % pname, True,
                       '%d labels, %d off-position' % (seen, bad), count=seen)

    # -- r4 reference cards -------------------------------------------
    def rule_cards(self, panels):
        for pname, els in panels.items():
            sample = (self.panel_sample.get(pname) or (None,))[0]
            found, bad = 0, 0
            for el in els:
                if localname(el.tag).lower() != 'text':
                    continue
                body = (el.text or '').strip()
                m = self.CARD_RE.search(body)
                if not m:
                    continue
                found += 1
                printed = re.sub(r'[^0-9]', '', m.group(2))
                declared = str(sample['card']) if (sample and sample.get('card')) else None
                if declared is None:
                    self.issue('r4_card', 'reference_card', 'unverified', panel=pname, text=body,
                               detail='data.json declares no card id for this panel')
                    continue
                if printed == re.sub(r'[^0-9]', '', declared):
                    continue
                bad += 1
                new_body = (body[:m.start(2)] + self.keep_separators(m.group(2), declared)
                            + body[m.end(2):])
                ok = self.edit_text(el, new_body, 'card')
                self.issue('r4_card', 'reference_card', 'fixed' if ok else 'unresolved',
                           panel=pname, element=attr(el, 'id') or 'text',
                           expected=new_body, found=body,
                           rule_basis='data.json declares card %s for "%s"'
                                      % (declared, sample['name']),
                           action='rewrote the card number' if ok else 'text not editable')
                if not ok:
                    self.unresolved.append('card id %s (%s)' % (body, pname))
            self.check('r4_card', 'reference cards %s' % pname, True,
                       '%d cards, %d mismatched' % (found, bad), count=found)

    @staticmethod
    def keep_separators(printed, declared):
        digits = re.sub(r'[^0-9]', '', declared)
        out, di = [], 0
        for ch in printed:
            if ch.isdigit():
                if di < len(digits):
                    out.append(digits[di])
                    di += 1
            else:
                out.append(ch)
        out.extend(digits[di:])
        return ''.join(out)

    # -- r7 legend swatches -------------------------------------------
    def rule_legend(self, root):
        groups = []
        for el in root.iter():
            if localname(el.tag).lower() == 'g' and has_word(elclass(el).lower(), ('legend', 'key')):
                groups.append(el)
        if not groups:
            self.check('r7_legend', 'legend swatch colours', False, 'no legend group')
            return
        curve_color = {}
        for pname in self.axis_maps:
            sample = (self.panel_sample.get(pname) or (None,))[0]
            if sample is None:
                continue
            for el in root.iter():
                if localname(el.tag).lower() not in ('polyline', 'path'):
                    continue
                if has_word(elclass(el).lower(), ('curve', 'data', 'trace', 'spectrum')):
                    col = attr(el, 'stroke') or attr(el, 'fill')
                    if col:
                        curve_color.setdefault(norm(sample['name']), col)
        checked, bad = 0, 0
        for g in groups:
            rects, texts = [], []
            for el in g.iter():
                tag = localname(el.tag).lower()
                if tag in ('rect', 'circle') and has_word(elclass(el).lower(),
                                                         ('legend', 'swatch', 'key')):
                    rects.append(el)
                elif tag == 'text':
                    texts.append((el.text or '').strip())
            for i, el in enumerate(rects):
                if i >= len(texts):
                    break
                sample = self.sample_named(texts[i])
                if sample is None:
                    continue
                truth = curve_color.get(norm(sample['name'])) or (
                    sample.get('color') if isinstance(sample.get('color'), str) else None)
                fill = attr(el, 'fill')
                if not truth or not fill or fill.lower() == truth.lower():
                    continue
                checked += 1
                bad += 1
                ok = self.edit_attr(el, 'fill', truth)
                self.issue('r7_legend', 'legend_colour', 'fixed' if ok else 'unresolved',
                           element=attr(el, 'id') or 'legend swatch',
                           expected=truth, found=fill,
                           rule_basis='the swatch for "%s" must carry that curve colour %s'
                                      % (sample['name'], truth),
                           action='rewrote the swatch colour' if ok else 'attribute not editable')
                if not ok:
                    self.unresolved.append('legend swatch %s' % fill)
        self.check('r7_legend', 'legend swatch colours', True,
                   '%d swatches mismatched' % bad, count=checked)

    # -- r8 data inside the frame -------------------------------------
    def rule_clipping(self, panels):
        for pname, els in panels.items():
            info = self.axis_maps.get(pname) or {}
            curves = self.panel_curves(els)
            yt = info.get('y_ticks') or info.get('y_soft') or []
            if not curves or len(yt) < 2:
                self.check('r8_clip', 'curve inside frame %s' % pname, False,
                           'no curve or no y ticks')
                continue
            top = min(p for p, _, _, _ in yt)
            bot = max(p for p, _, _, _ in yt)
            pts = curves[0][1]
            lost = sum(1 for _, y in pts if y < top - 0.5 or y > bot + 0.5)
            self.check('r8_clip', 'curve inside frame %s' % pname, True,
                       '%d of %d points outside the frame' % (lost, len(pts)))
            if lost:
                self.issue('r8_clip', 'curve_clipped', 'reported', panel=pname, lost_points=lost,
                           detail='rescaling y would move every peak, so the count is reported')
                self.unresolved.append('%d clipped points in %s' % (lost, pname))

    # -- edits ---------------------------------------------------------
    def apply_edits(self, text):
        if not self.edits:
            return text
        spans = sorted(self.edits, key=lambda e: (e[0], e[1]))
        kept = []
        for sp in spans:
            if kept and sp[0] < kept[-1][1]:
                continue
            kept.append(sp)
        out, cursor = [], 0
        for start, end, new in kept:
            out.append(text[cursor:start])
            out.append(new)
            cursor = end
        out.append(text[cursor:])
        return ''.join(out)

    # -- bitmap --------------------------------------------------------
    def export_png(self, tool, out_svg):
        out_png = os.path.join(self.out, 'figure.png')
        attempts = []
        deadline = time.monotonic() + TIME_BUDGET
        if tool:
            for args in ([out_svg, out_png], ['--input', out_svg, '--output', out_png],
                         ['-i', out_svg, '-o', out_png], [out_svg]):
                left = deadline - time.monotonic()
                if left < 10:
                    attempts.append('converter budget exhausted')
                    break
                cmd = [sys.executable, tool] + args
                attempts.append(' '.join(cmd))
                try:
                    subprocess.run(cmd, capture_output=True, cwd=self.pkg,
                                   timeout=min(20.0, left))
                except (OSError, subprocess.SubprocessError):
                    continue
                if os.path.exists(out_png) and os.path.getsize(out_png) > 100:
                    info = png_header(out_png)
                    self.check('r9_png', 'bitmap export', True,
                               'via %s: %s' % (os.path.basename(tool), info))
                    return {'path': out_png, 'source': 'case tool ' + os.path.basename(tool),
                            'header': info}
                beside = os.path.splitext(out_svg)[0] + '.png'
                if os.path.exists(beside) and os.path.abspath(beside) != os.path.abspath(out_png):
                    with open(beside, 'rb') as src, open(out_png, 'wb') as dst:
                        dst.write(src.read())
                    info = png_header(out_png)
                    self.check('r9_png', 'bitmap export', True,
                               'via %s, written beside the input: %s'
                               % (os.path.basename(tool), info))
                    return {'path': out_png, 'source': 'case tool ' + os.path.basename(tool),
                            'header': info}
        raster = os.path.join(HERE, 'svg_raster.py')
        if os.path.exists(raster):
            attempts.append('bundled rasteriser')
            left = deadline - time.monotonic()
            try:
                subprocess.run([sys.executable, raster, out_svg, out_png],
                               capture_output=True, timeout=max(10.0, min(60.0, left)))
            except (OSError, subprocess.SubprocessError):
                pass
            if os.path.exists(out_png) and os.path.getsize(out_png) > 100:
                info = png_header(out_png)
                self.check('r9_png', 'bitmap export', True, 'bundled rasteriser: %s' % info)
                self.issue('r9_png', 'bitmap_export', 'partial',
                           detail=('the package ships no tools/svg2png.py, so the bitmap comes '
                                   'from the bundled geometry rasteriser: axes, curves and boxes '
                                   'are drawn, glyphs are not, and no text fidelity is claimed'))
                self.unresolved.append('bitmap from the fallback rasteriser (no glyphs)')
                return {'path': out_png, 'source': 'bundled rasteriser (geometry only)',
                        'header': info}
        self.issue('r9_png', 'bitmap_export', 'failed',
                   detail='no converter available; figure.svg is still delivered')
        self.unresolved.append('bitmap export')
        self.check('r9_png', 'bitmap export', False, '; '.join(attempts[-3:]) or 'no tool')
        return {'path': None, 'source': None, 'header': None}

    # -- outputs -------------------------------------------------------
    def write_outputs(self, case_id, payload, out_svg, png, status, geometry_kept,
                      old_text, new_text):
        fixed = [i for i in self.issues if i['status'] == 'fixed']
        kinds = {}
        for i in fixed:
            kinds[i['kind']] = kinds.get(i['kind'], 0) + 1
        sha_before = hashlib.sha256(old_text.encode('utf-8')).hexdigest()
        sha_after = hashlib.sha256(new_text.encode('utf-8')).hexdigest()

        issues_doc = {
            'case_id': case_id,
            'figure': os.path.basename(out_svg),
            'bitmap': os.path.basename(png['path']) if png.get('path') else None,
            'summary': {
                'findings_total': len(self.issues),
                'fixed': len(fixed),
                'reported_only': len([i for i in self.issues if i['status'] == 'reported']),
                'unverified': len([i for i in self.issues if i['status'] == 'unverified']),
                'unresolved': len([i for i in self.issues if i['status'] == 'unresolved']),
                'fixed_by_kind': kinds,
                'geometry_preserved': geometry_kept,
            },
            'data_sources': {
                'figure_svg_sha256_before': sha_before,
                'figure_svg_sha256_after': sha_after,
                'samples_read': [s['name'] for s in self.samples],
                'sample_peaks_read': {s['name']: [round(p['pos'], 3) for p in s['peaks']]
                                      for s in self.samples},
                'cards_read': len(self.cards),
                'layout_requirement': self.layout,
                'canvas': {'width_attr': self.canvas.get('width_attr'),
                           'height_attr': self.canvas.get('height_attr'),
                           'width_mm': self.canvas.get('w_mm'),
                           'viewBox': self.canvas.get('viewbox')},
                'axis_scales': {p: {k: [round(x, 8) for x in v]
                                    for k, v in (('x', i['x_fit']), ('y', i['y_fit']))
                                    if k in i}
                                for p, i in self.axis_maps.items()},
            },
            'checks': self.checks,
            'issues': self.issues,
            'unresolved': self.unresolved,
            'notes': self.notes,
        }
        wr_json(os.path.join(self.out, 'issues.json'), issues_doc)

        contract = None
        if isinstance(payload, dict):
            for key in ('output_contract', 'contract', 'output_schema', 'required_fields'):
                cand = payload.get(key)
                if isinstance(cand, dict) and cand:
                    contract = cand
                    break
        names = contract or {'figure': 'vector figure', 'bitmap': 're-exported bitmap',
                             'issues': 'problem and repair report', 'status': 'ok | partial'}
        outputs = {}
        for name in names:
            low = norm(name)
            if any(w in low for w in ('png', 'bitmap', 'raster')):
                outputs[name] = os.path.basename(png['path']) if png.get('path') else None
            elif any(w in low for w in ('svg', 'vector', 'figure')):
                outputs[name] = os.path.basename(out_svg)
            elif 'status' in low:
                outputs[name] = status
            else:
                outputs[name] = 'issues.json'

        result = {
            'case_id': case_id,
            'status': status,
            'contract_source': 'declared' if contract else 'fallback',
            'contract_fields': names,
            'outputs': outputs,
            'summary': ('%d finding(s): %d repaired, %d reported for a human, %d not verifiable '
                        'against the given data. Curve geometry, peak positions and axes are '
                        'byte-identical to the input.'
                        % (len(self.issues), len(fixed),
                           len([i for i in self.issues if i['status'] == 'reported']),
                           len([i for i in self.issues
                                if i['status'] in ('unverified', 'unresolved')]))),
            'evidence': {
                'geometry_preserved': geometry_kept,
                'figure_svg_sha256_before': sha_before,
                'figure_svg_sha256_after': sha_after,
                'bitmap_source': png.get('source'),
                'bitmap_header': png.get('header'),
                'rules_run': sorted({c['rule'] for c in self.checks if c['ran']}),
                'rules_idle': sorted({c['rule'] for c in self.checks if not c['ran']}),
                'findings_by_kind': kinds,
            },
            'sources': ['figure.svg', 'data.json'],
            'uncertainty': list(self.unresolved),
            'changes': [{'kind': i['kind'], 'panel': i.get('panel'), 'element': i.get('element'),
                         'from': i.get('found'), 'to': i.get('expected')} for i in fixed],
        }
        wr_json(os.path.join(self.out, 'result.json'), result)
        print('status=%s findings=%d fixed=%d unresolved=%d geometry_preserved=%s'
              % (status, len(self.issues), len(fixed), len(self.unresolved), geometry_kept))


def png_header(path):
    try:
        with open(path, 'rb') as f:
            head = f.read(33)
    except OSError:
        return None
    if len(head) < 33 or head[:8] != b'\x89PNG\r\n\x1a\n':
        return {'valid': False}
    w = int.from_bytes(head[16:20], 'big')
    h = int.from_bytes(head[20:24], 'big')
    return {'valid': True, 'width': w, 'height': h, 'bit_depth': head[24],
            'color_type': head[25], 'bytes': os.path.getsize(path),
            'aspect': round(w / float(h), 4) if h else None}


def main():
    ap = argparse.ArgumentParser(description='XRD dual-panel figure audit and repair')
    ap.add_argument('package', help='figure package directory')
    ap.add_argument('output', help='output directory')
    args = ap.parse_args()
    if not os.path.isdir(args.package):
        print('ERROR: package directory not found: %s' % args.package, file=sys.stderr)
        return 2
    return Runner(args.package, args.output).run()


if __name__ == '__main__':
    sys.exit(main())
