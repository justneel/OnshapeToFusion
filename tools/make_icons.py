# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Neel
"""Draw the toolbar icons into OnshapeLink/resources (no dependencies).

  python3 tools/make_icons.py
"""
import math
import os
import struct
import zlib

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "OnshapeLink", "resources")
SIZES = {"16x16.png": 16, "32x32.png": 32, "16x16@2x.png": 32, "32x32@2x.png": 64}
SS = 4  # supersampling per axis


def png(path, w, h, rgba):
    raw = b"".join(b"\x00" + bytes(rgba[y * w * 4:(y + 1) * w * 4]) for y in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        f.write(chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)))
        f.write(chunk(b"IDAT", zlib.compress(raw, 9)))
        f.write(chunk(b"IEND", b""))


def render(size, inside, color):
    """inside(x, y) -> bool in unit coords (y up). Returns RGBA bytes."""
    out = bytearray()
    for py in range(size):
        for px in range(size):
            hits = 0
            for sy in range(SS):
                for sx in range(SS):
                    x = (px + (sx + 0.5) / SS) / size
                    y = 1 - (py + (sy + 0.5) / SS) / size
                    hits += inside(x, y)
            a = round(255 * hits / (SS * SS))
            out += bytes(color) + bytes([a])
    return out


def seg_dist(x, y, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = max(0, min(1, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(x - ax - t * dx, y - ay - t * dy)


def link_icon(stroke):
    d = 0.11 / math.sqrt(2)
    rings = []
    for cx, cy in ((0.34, 0.34), (0.66, 0.66)):
        rings.append((cx - d, cy - d, cx + d, cy + d))
    R = 0.15

    def inside(x, y):
        return any(abs(seg_dist(x, y, *r) - R) < stroke / 2 for r in rings)

    return inside


def tri(x, y, a, b, c):
    def side(p, q):
        return (q[0] - p[0]) * (y - p[1]) - (q[1] - p[1]) * (x - p[0])

    s1, s2, s3 = side(a, b), side(b, c), side(c, a)
    return (s1 >= 0 and s2 >= 0 and s3 >= 0) or (s1 <= 0 and s2 <= 0 and s3 <= 0)


def update_icon(stroke):
    R = 0.3
    arcs = [(25, 150), (205, 330)]  # degrees, counter-clockwise
    heads = []
    for _, end in arcs:
        e = math.radians(end)
        tip = math.radians(end + 32)
        w = stroke * 1.9
        heads.append((
            (0.5 + (R - w) * math.cos(e), 0.5 + (R - w) * math.sin(e)),
            (0.5 + (R + w) * math.cos(e), 0.5 + (R + w) * math.sin(e)),
            (0.5 + R * math.cos(tip), 0.5 + R * math.sin(tip)),
        ))

    def inside(x, y):
        r = math.hypot(x - 0.5, y - 0.5)
        ang = math.degrees(math.atan2(y - 0.5, x - 0.5)) % 360
        if abs(r - R) < stroke / 2 and any(a <= ang <= b for a, b in arcs):
            return True
        return any(tri(x, y, *h) for h in heads)

    return inside


def main():
    icons = {"link": (link_icon, (26, 111, 216)), "update": (update_icon, (46, 158, 79))}
    for name, (make, color) in icons.items():
        d = os.path.join(OUT, name)
        os.makedirs(d, exist_ok=True)
        for fname, size in SIZES.items():
            stroke = 0.13 if size <= 16 else 0.095
            png(os.path.join(d, fname), size, size, render(size, make(stroke), color))
    print("icons written to", os.path.normpath(OUT))


if __name__ == "__main__":
    main()
