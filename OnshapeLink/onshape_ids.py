# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Neel
"""Find Fusion BRep entities by Onshape's stable entity IDs (prototype).

Onshape gives every face, edge and vertex an ID that survives model changes
(an edge keeps its ID when a dimension changes). The add-in saves Onshape's
topology for each import (IDs plus geometry, see OnshapeClient.studio_details).
Because that topology describes exactly the geometry that was imported, each
Fusion entity can be mapped to its Onshape ID by geometry. Nothing is stored
on the Fusion entities themselves.

Edges are split on the way: Onshape's ACIS export and Fusion's import both cut
closed edges into pieces, so one Onshape edge can be several Fusion edges.
Each Fusion edge maps to (parent Onshape ID, frac), where frac is where its
midpoint sits along the parent (0 = start, 1 = end). After an update, the
piece with the same parent ID and the nearest frac is the match.
"""

import math

import adsk.fusion

TOL = 1e-3  # cm (0.01 mm)

log = print  # replaced by the add-in with its file logger

_SURFACE = {"PLANE": 0, "CYLINDER": 1, "CONE": 2, "SPHERE": 3, "TORUS": 4}  # SurfaceTypes


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _norm(a):
    return math.sqrt(_dot(a, a))


def _dist(a, b):
    return _norm(_sub(a, b))


def _p(p):
    return (p.x, p.y, p.z)


def topology_ids(details):
    """Every entity ID in a saved topology."""
    return [o["id"] for kind in ("faces", "edges", "vertices") for o in details[kind]]


def translate_topology(details, ids):
    """A copy of a saved topology with its IDs replaced by the current ones.

    ids: {old id: [current ids]}. An entity that is gone (or was split) gets an
    ID that matches nothing, because its old ID may now be another entity's.
    """
    def new(i):
        t = ids.get(i) or []
        return t[0] if len(t) == 1 else "gone:" + i

    out = dict(details)
    for kind in ("faces", "edges", "vertices"):
        out[kind] = [dict(o, id=new(o["id"])) for o in details[kind]]
    for f in out["faces"]:
        f["edges"] = [new(i) for i in f["edges"]]
    return out


class _OsEdge:
    """An Onshape edge, with a test for "this point is on it" and where."""

    def __init__(self, d):
        self.id, self.type, self.len = d["id"], d.get("type"), d["len"]
        self.s, self.m, self.e = d["s"], d["m"], d["e"]
        self.closed = _dist(self.s, self.e) <= TOL
        if self.type == "LINE":
            self.o, self.d = d["o"], d["d"]
            self.ts = _dot(_sub(self.s, self.o), self.d)
            self.te = _dot(_sub(self.e, self.o), self.d)
        elif self.type == "CIRCLE":
            self.o, self.n, self.r = d["o"], d["n"], d["r"]
            w = _sub(self.s, self.o)
            w = _sub(w, tuple(_dot(w, self.n) * c for c in self.n))
            ln = _norm(w) or 1.0
            self.u = tuple(c / ln for c in w)
            self.v = _cross(self.n, self.u)
            self.sweep = 2 * math.pi if self.closed else self.len / self.r
            self.sign = 1.0
            if not self.closed:  # which way round does it run from the start?
                th = self._angle(self.m)
                if abs(th - self.sweep / 2) > abs((2 * math.pi - th) - self.sweep / 2):
                    self.sign = -1.0

    def _angle(self, p, sign=1.0):
        w = _sub(p, self.o)
        th = math.atan2(sign * _dot(w, self.v), _dot(w, self.u))
        return th % (2 * math.pi)

    def where(self, p):
        """frac along the edge (0..1) if p lies on it, else None."""
        if self.type == "LINE":
            w = _sub(p, self.o)
            t = _dot(w, self.d)
            if _norm(_sub(w, tuple(t * c for c in self.d))) > TOL:
                return None
            lo, hi = min(self.ts, self.te), max(self.ts, self.te)
            if t < lo - TOL or t > hi + TOL:
                return None
            span = self.te - self.ts
            return (t - self.ts) / span if abs(span) > 1e-12 else 0.0
        if self.type == "CIRCLE":
            w = _sub(p, self.o)
            h = _dot(w, self.n)
            if abs(h) > TOL:
                return None
            rad = _sub(w, tuple(h * c for c in self.n))
            if abs(_norm(rad) - self.r) > TOL:
                return None
            th = self._angle(p, self.sign)
            if th > self.sweep + TOL / self.r:
                if 2 * math.pi - th <= TOL / self.r:
                    th = 0.0  # just before the start
                else:
                    return None
            return th / self.sweep
        # other curves: only the exact start, mid and end points are known
        for f, q in ((0.0, self.s), (0.5, self.m), (1.0, self.e)):
            if _dist(p, q) <= TOL:
                return f
        return None


class BodyMap:
    """Maps a Fusion body's entities to Onshape IDs, using saved topology."""

    def __init__(self, body, details):
        self.body = body
        self.details = details
        self._built = False

    def _build(self):
        if self._built:
            return
        self._built = True
        d = self.details
        os_edges = [_OsEdge(e) for e in d["edges"]]
        self.edges = {}  # tempId -> (osid, frac)
        self.faces = {}  # tempId -> osid
        self.verts = {}  # tempId -> osid
        self.by_id = {"edge": {}, "face": {}, "vertex": {}}  # osid -> [(entity, frac)]
        stats = {"edges": [0, 0, 0], "faces": [0, 0], "vertices": [0, 0]}  # mapped, pieces, total

        for e in self.body.edges:
            stats["edges"][2] += 1
            ev = e.evaluator
            _, a, b = ev.getEndPoints()
            _, t0, t1 = ev.getParameterExtents()
            _, mid = ev.getPointAtParameter((t0 + t1) / 2.0)
            a, b, mid = _p(a), _p(b), _p(mid)
            hit = None
            for oe in os_edges:
                if _dist(mid, oe.m) > oe.len / 2.0 + TOL:  # chord <= half the arc
                    continue
                f = oe.where(mid)
                if f is None or oe.where(a) is None or oe.where(b) is None:
                    continue
                hit = (oe.id, f)
                break
            if hit:
                self.edges[e.tempId] = hit
                self.by_id["edge"].setdefault(hit[0], []).append((e, hit[1]))
                stats["edges"][0] += 1
        for es in self.by_id["edge"].values():
            if len(es) > 1:
                stats["edges"][1] += len(es)

        os_faces = d["faces"]
        for f in self.body.faces:
            stats["faces"][1] += 1
            mine = {self.edges[e.tempId][0] for e in f.edges if e.tempId in self.edges}
            hit = [o for o in os_faces if mine and set(o["edges"]) == mine]
            if len(hit) != 1:
                st = f.geometry.surfaceType
                hit = [o for o in os_faces
                       if abs(o["area"] - f.area) <= max(TOL, 1e-6 * f.area)
                       and _SURFACE.get(o["type"], st) == st]
                if len(hit) > 1 and hit[0].get("lo"):
                    c = _p(f.centroid)
                    inside = [o for o in hit
                              if all(o["lo"][i] - TOL <= c[i] <= o["hi"][i] + TOL for i in range(3))]
                    hit = inside if inside else hit
            if len(hit) == 1:
                self.faces[f.tempId] = hit[0]["id"]
                self.by_id["face"].setdefault(hit[0]["id"], []).append((f, None))
                stats["faces"][0] += 1

        for v in self.body.vertices:
            stats["vertices"][1] += 1
            p = _p(v.geometry)
            hit = [o for o in d["vertices"] if _dist(p, o["p"]) <= TOL]
            if len(hit) == 1:
                self.verts[v.tempId] = hit[0]["id"]
                self.by_id["vertex"].setdefault(hit[0]["id"], []).append((v, None))
                stats["vertices"][0] += 1

        log("osid: mapped %d/%d edges (%d are pieces of split Onshape edges), %d/%d faces, "
            "%d/%d vertices (the rest are split points with no Onshape vertex)"
            % (stats["edges"][0], stats["edges"][2], stats["edges"][1],
               stats["faces"][0], stats["faces"][1], stats["vertices"][0], stats["vertices"][1]))

    def ref(self, ent):
        """(kind, osid, frac) for a native BRep entity, or None if unmapped."""
        self._build()
        e = adsk.fusion.BRepEdge.cast(ent)
        if e:
            hit = self.edges.get(e.tempId)
            return ("edge",) + hit if hit else None
        f = adsk.fusion.BRepFace.cast(ent)
        if f:
            i = self.faces.get(f.tempId)
            return ("face", i, None) if i else None
        v = adsk.fusion.BRepVertex.cast(ent)
        if v:
            i = self.verts.get(v.tempId)
            return ("vertex", i, None) if i else None
        return None

    def find(self, ref):
        """The entity for a ref from ref() on the old body, or None."""
        self._build()
        kind, osid, frac = ref
        cands = self.by_id[kind].get(osid) or []
        if not cands:
            return None
        if frac is None or len(cands) == 1:
            return cands[0][0]
        return min(cands, key=lambda c: abs(c[1] - frac))[0]
