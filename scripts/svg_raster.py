#!/usr/bin/env python3
"""Minimal SVG -> PNG rasteriser used only when the case ships no converter.

Usage: python3 svg_raster.py <figure.svg> <figure.png> [--dpi 600]

Draws lines, polylines, polygons, simple paths (M/L/H/V/Z), rectangles and
circles with their stroke and fill colours. Text is counted and reported but
not rendered: this file is a safety net that keeps a bitmap with the correct
pixel size available, it does not claim glyph fidelity.

Standard library only: xml.etree, zlib, struct, binascii, re.
"""

import argparse
import os
import re
import struct
import sys
import zlib
import xml.etree.ElementTree as ET

NAMED = {'black': (0, 0, 0), 'white': (255, 255, 255), 'red': (255, 0, 0),
         'green': (0, 128, 0), 'blue': (0, 0, 255), 'gray': (128, 128, 128),
         'grey': (128, 128, 128), 'none': None, 'transparent': None}


def localname(tag):
    return tag.split('}')[-1] if '}' in tag else tag


def get(el, name, default=None):
    for k, v in el.attrib.items():
        if localname(k).lower() == name.lower():
            return v
    return default


def color(raw):
    if not raw:
        return None
    s = raw.strip().lower()
    if s in NAMED:
        return NAMED[s]
    m = re.match(r'^#([0-9a-f]{3})$', s)
    if m:
        h = m.group(1)
        return tuple(int(c * 2, 16) for c in h)
    m = re.match(r'^#([0-9a-f]{6})$', s)
    if m:
        h = m.group(1)
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    m = re.match(r'^rgba?\(([^)]+)\)$', s)
    if m:
        parts = [p.strip() for p in m.group(1).split(',')]
        try:
            vals = [float(p.rstrip('%')) * (2.55 if p.endswith('%') else 1) for p in parts[:3]]
            return tuple(max(0, min(255, int(round(v)))) for v in vals)
        except ValueError:
            return None
    return None


def to_mm(raw):
    m = re.match(r'^\s*([\d.]+)\s*(mm|cm|in|pt|px)?\s*$', raw or '')
    if not m:
        return None
    v = float(m.group(1))
    unit = (m.group(2) or 'px').lower()
    return {'mm': v, 'cm': v * 10.0, 'in': v * 25.4,
            'pt': v * 25.4 / 72.0, 'px': v * 25.4 / 96.0}[unit]


class Canvas(object):
    def __init__(self, w, h):
        self.w, self.h = w, h
        self.buf = bytearray(b'\xff' * (w * h * 3))

    def px(self, x, y, rgb):
        if 0 <= x < self.w and 0 <= y < self.h:
            i = (y * self.w + x) * 3
            self.buf[i:i + 3] = bytes(rgb)

    def dot(self, cx, cy, r, rgb):
        r = max(0.5, r)
        x0, x1 = int(cx - r - 1), int(cx + r + 1)
        y0, y1 = int(cy - r - 1), int(cy + r + 1)
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
                    self.px(x, y, rgb)

    def line(self, x0, y0, x1, y1, w, rgb, dash=None):
        r = max(0.5, w / 2.0)
        x0, y0, x1, y1 = int(round(x0)), int(round(y0)), int(round(x1)), int(round(y1))
        dx, dy = x1 - x0, y1 - y0
        n = max(abs(dx), abs(dy))
        if n == 0:
            self.dot(x0, y0, r, rgb)
            return
        for i in range(n + 1):
            t = i / float(n)
            x = x0 + dx * t
            y = y0 + dy * t
            if dash:
                on, off = dash
                if (i % (on + off)) >= on:
                    continue
            self.dot(x, y, r, rgb)

    def save(self, path):
        raw = bytearray()
        for y in range(self.h):
            raw.append(0)
            raw.extend(self.buf[y * self.w * 3:(y + 1) * self.w * 3])

        def chunk(tag, data):
            out = struct.pack('>I', len(data)) + tag + data
            return out + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)

        png = b'\x89PNG\r\n\x1a\n'
        png += chunk(b'IHDR', struct.pack('>IIBBBBB', self.w, self.h, 8, 2, 0, 0, 0))
        png += chunk(b'IDAT', zlib.compress(bytes(raw), 6))
        png += chunk(b'IEND', b'')
        with open(path, 'wb') as f:
            f.write(png)


def stroke_width(el):
    return get(el, 'stroke-width') or '1'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('svg')
    ap.add_argument('png')
    ap.add_argument('--dpi', type=float, default=600.0)
    args = ap.parse_args()

    tree = ET.parse(args.svg)
    root = tree.getroot()
    vb = get(root, 'viewBox') or ''
    parts = [float(x) for x in re.split(r'[\s,]+', vb.strip()) if x and re.match(r'^-?[\d.]+$', x)]
    if len(parts) != 4:
        w = to_mm(get(root, 'width')) or 85.0
        h = to_mm(get(root, 'height')) or 60.0
        parts = [0.0, 0.0, w * args.dpi / 25.4 / 25.4, h * args.dpi / 25.4 / 25.4]
    x0, y0, vbw, vbh = parts
    wmm = to_mm(get(root, 'width')) or (vbw * 25.4 / 96.0)
    if wmm <= 0:
        wmm = 85.0
    scale = (wmm / vbw) * args.dpi / 25.4
    W = max(1, int(round(vbw * scale)))
    H = max(1, int(round(vbh * scale)))
    cap = 8000
    if W > cap or H > cap:
        f = cap / float(max(W, H))
        W, H = int(W * f), int(H * f)
        scale *= f
    canvas = Canvas(W, H)

    def tx(x):
        return (x - x0) * scale

    def ty(y):
        return (y - y0) * scale

    def width_of(el, fallback=1.0):
        try:
            return float(stroke_width(el)) * scale
        except ValueError:
            return fallback * scale

    def dash_of(el):
        raw = get(el, 'stroke-dasharray')
        if not raw:
            return None
        try:
            vals = [float(v) for v in re.split(r'[\s,]+', raw) if v]
            if len(vals) >= 2 and vals[1] > 0:
                return (max(1, int(vals[0] * scale)), max(1, int(vals[1] * scale)))
        except ValueError:
            pass
        return None

    texts, drawn = 0, 0
    for el in root.iter():
        tag = localname(el.tag).lower()
        if tag == 'text':
            texts += 1
            continue
        stroke = color(get(el, 'stroke'))
        fill = color(get(el, 'fill'))
        if tag == 'line':
            if stroke:
                canvas.line(tx(float(get(el, 'x1') or 0)), ty(float(get(el, 'y1') or 0)),
                            tx(float(get(el, 'x2') or 0)), ty(float(get(el, 'y2') or 0)),
                            width_of(el), stroke, dash_of(el))
                drawn += 1
        elif tag in ('polyline', 'polygon'):
            raw = get(el, 'points') or ''
            nums = [float(v) for v in re.findall(r'-?\d*\.?\d+(?:[eE][-+]?\d+)?', raw)]
            pts = [(tx(nums[i]), ty(nums[i + 1])) for i in range(0, len(nums) - 1, 2)]
            col = stroke
            if tag == 'polygon' and fill and not stroke:
                # filled polygon: scanline
                for yy in range(int(min(p[1] for p in pts)), int(max(p[1] for p in pts)) + 1):
                    xs = []
                    for i in range(len(pts)):
                        a, b = pts[i], pts[(i + 1) % len(pts)]
                        if (a[1] <= yy < b[1]) or (b[1] <= yy < a[1]):
                            xs.append(a[0] + (yy - a[1]) * (b[0] - a[0]) / (b[1] - a[1]))
                    xs.sort()
                    for i in range(0, len(xs) - 1, 2):
                        for xx in range(int(xs[i]), int(xs[i + 1]) + 1):
                            canvas.px(xx, yy, fill)
                drawn += 1
                continue
            if col and len(pts) >= 2:
                for i in range(len(pts) - 1):
                    canvas.line(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1],
                                width_of(el), col, dash_of(el))
                drawn += 1
        elif tag == 'path':
            d = get(el, 'd') or ''
            tokens = re.findall(r'[MmLlHhVvZz]|-?\d*\.?\d+(?:[eE][-+]?\d+)?', d)
            cur = (0.0, 0.0)
            cmd = None
            i = 0
            col = stroke or fill
            while col and i < len(tokens):
                t = tokens[i]
                if re.match(r'^[A-Za-z]$', t):
                    cmd = t
                    i += 1
                    continue
                try:
                    if cmd == 'M':
                        cur = (tx(float(tokens[i])), ty(float(tokens[i + 1])))
                        i += 2
                        continue
                    elif cmd == 'm':
                        cur = (cur[0] + float(tokens[i]) * scale, cur[1] + float(tokens[i + 1]) * scale)
                        i += 2
                        continue
                    if cmd in ('L', 'l'):
                        if cmd == 'L':
                            nxt = (tx(float(tokens[i])), ty(float(tokens[i + 1])))
                        else:
                            nxt = (cur[0] + float(tokens[i]) * scale,
                                   cur[1] + float(tokens[i + 1]) * scale)
                        i += 2
                    elif cmd in ('H', 'h'):
                        v = float(tokens[i])
                        nxt = ((tx(v) if cmd == 'H' else cur[0] + v * scale), cur[1])
                        i += 1
                    elif cmd in ('V', 'v'):
                        v = float(tokens[i])
                        nxt = (cur[0], (ty(v) if cmd == 'V' else cur[1] + v * scale))
                        i += 1
                    else:
                        i += 1
                        continue
                    canvas.line(cur[0], cur[1], nxt[0], nxt[1], width_of(el), col, dash_of(el))
                    cur = nxt
                except (IndexError, ValueError):
                    break
            drawn += 1
        elif tag == 'rect':
            x = tx(float(get(el, 'x') or 0))
            y = ty(float(get(el, 'y') or 0))
            w = float(get(el, 'width') or 0) * scale
            h = float(get(el, 'height') or 0) * scale
            if fill:
                for yy in range(int(y), int(y + h) + 1):
                    for xx in range(int(x), int(x + w) + 1):
                        canvas.px(xx, yy, fill)
            if stroke:
                canvas.line(x, y, x + w, y, width_of(el), stroke)
                canvas.line(x + w, y, x + w, y + h, width_of(el), stroke)
                canvas.line(x + w, y + h, x, y + h, width_of(el), stroke)
                canvas.line(x, y + h, x, y, width_of(el), stroke)
            drawn += 1
        elif tag in ('circle', 'ellipse'):
            cx, cy = tx(float(get(el, 'cx') or 0)), ty(float(get(el, 'cy') or 0))
            r = float(get(el, 'r') or 0) * scale
            col = stroke or fill
            if col and r > 0:
                canvas.dot(cx, cy, r, col)
                drawn += 1

    canvas.save(args.png)
    print('raster: %dx%d px from %.1f mm wide viewBox, %d shapes, %d text nodes skipped'
          % (W, H, wmm, drawn, texts))
    return 0


if __name__ == '__main__':
    sys.exit(main())
