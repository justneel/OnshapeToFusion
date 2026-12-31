# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Neel
"""Keep CAM geometry selections working across an Onshape update.

When a linked body's geometry is swapped, every face, edge and vertex in it is
new, so toolpath selections (contours, faces, ...) lose their references even
where the geometry did not change. Before the swap we record what each
selection points at, by geometry; after the swap we find the same geometry on
the new body and set the selections again.

A selection is only touched when every one of its entities is found again, so
a contour on geometry that really changed stays flagged for re-picking.
"""

import adsk.cam
import adsk.core
import adsk.fusion

from . import onshape_ids

TOL = 1e-3  # cm (0.01 mm)

# How selections are found again after an update (set by the add-in):
#   "geometry"   - same geometry on the new body (to within TOL)
#   "onshape_id" - same Onshape entity ID (prototype); entities without an ID
#                  fall back to geometry
#   "off"        - do nothing, to see what Fusion keeps on its own
MODE = "geometry"

# Writable settings on the selection classes (open/closed, direction,
# extensions, loop and side choices, ...). They are reset when the model
# changes, so they are saved before the update and restored after.
SEL_ATTRS = (
    "isOpen", "isReverted", "extensionMethod", "extensionType",
    "startExtensionLength", "endExtensionLength",
    "loopType", "sideType", "isSelectingSamePlaneFaces", "isSetupModelSelected",
    "silhouetteTolerance", "areHolesIncluded", "minimumHoleDiameter",
    "minimumCornerRadius", "maximumCornerRadius", "minimumPocketDepth",
    "maximumPocketDepth",
)

log = print  # replaced by the add-in with its file logger


def _typed(sel):
    """The selection as its specific class, so its own settings are visible."""
    for name in ("ChainSelection", "FaceContourSelection", "PocketSelection",
                 "SilhouetteSelection", "PocketRecognitionSelection", "SketchSelection"):
        cls = getattr(adsk.cam, name, None)
        t = cls.cast(sel) if cls else None
        if t:
            return t
    return sel


def _path_ends(sel):
    """(start, end) of the chain Fusion resolved, in cm, or None.

    Uses CurveSelection.outputGeometry (not officially supported). The chain's
    direction decides which side of an open contour the tool runs on.
    """
    try:
        paths = sel.outputGeometry or []
        if not paths:
            return None
        first, last = paths[0], paths[-1]
        _, start, _ = first.item(0).evaluator.getEndPoints()
        _, _, end = last.item(last.count - 1).evaluator.getEndPoints()
        return (_pt(start), _pt(end))
    except Exception:
        return None


def _reversed(before, after):
    """True if after runs the opposite way to before (open chains only)."""
    if not before or not after or _close(before[0], before[1]):
        return False
    return (_close(before[0], after[1]) and _close(before[1], after[0])
            and not _close(before[0], after[0]))


def _settings(sel):
    out = {}
    for a in SEL_ATTRS:
        try:
            out[a] = getattr(sel, a)
        except Exception:
            pass
    return out


def _restore(sel, settings):
    for a, v in settings.items():
        try:
            if getattr(sel, a) != v:
                setattr(sel, a, v)
        except Exception as e:
            log("could not restore %s=%r: %s" % (a, v, e))


# ---------------------------------------------------------------------------
# geometric signatures
# ---------------------------------------------------------------------------
def _pt(p):
    return (p.x, p.y, p.z)


def _close(a, b, tol=TOL):
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def _ends_match(a, b):
    if len(a) != len(b):
        return False
    if not a:
        return True
    return (_close(a[0], b[0]) and _close(a[1], b[1])) or \
           (_close(a[0], b[1]) and _close(a[1], b[0]))


def signature(ent):
    """Describe a (native) BRep entity by its geometry, or None if unsupported."""
    edge = adsk.fusion.BRepEdge.cast(ent)
    if edge:
        ev = edge.evaluator
        _, t0, t1 = ev.getParameterExtents()
        _, mid = ev.getPointAtParameter((t0 + t1) / 2.0)
        ends = []
        if edge.startVertex and edge.endVertex:
            ends = [_pt(edge.startVertex.geometry), _pt(edge.endVertex.geometry)]
        return {"kind": "edge", "type": edge.geometry.curveType, "len": edge.length,
                "mid": _pt(mid), "ends": ends}
    face = adsk.fusion.BRepFace.cast(ent)
    if face:
        return {"kind": "face", "type": face.geometry.surfaceType, "area": face.area,
                "c": _pt(face.centroid)}
    vert = adsk.fusion.BRepVertex.cast(ent)
    if vert:
        return {"kind": "vertex", "p": _pt(vert.geometry)}
    return None


def matches(sig, cand):
    """True if two signatures describe the same geometry."""
    if sig["kind"] != cand["kind"]:
        return False
    if sig["kind"] == "edge":
        return (sig["type"] == cand["type"]
                and abs(sig["len"] - cand["len"]) <= TOL
                and _close(sig["mid"], cand["mid"])
                and _ends_match(sig["ends"], cand["ends"]))
    if sig["kind"] == "face":
        return (sig["type"] == cand["type"]
                and abs(sig["area"] - cand["area"]) <= max(TOL, 1e-6 * sig["area"])
                and _close(sig["c"], cand["c"]))
    return _close(sig["p"], cand["p"])


def _find(sig, body):
    pool = {"edge": body.edges, "face": body.faces, "vertex": body.vertices}[sig["kind"]]
    for ent in pool:
        try:
            if matches(sig, signature(ent)):
                return ent
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# snapshot / remap
# ---------------------------------------------------------------------------
def _cam(design):
    """The document's CAM product, or None if it has no Manufacture data yet.

    Looks through the products instead of using itemByProductType(), which
    raises "failed to find product" when there is none. In testing, the next
    Fusion API call then failed with the same error, even with that one caught.
    """
    products = design.parentDocument.products
    for i in range(products.count):
        cam = adsk.cam.CAM.cast(products.item(i))
        if cam:
            return cam
    return None


def _owners(cam):
    out = []
    for coll in (cam.setups, cam.allOperations):
        for i in range(coll.count):
            out.append(coll.item(i))
    return out


_maps = {}  # body key -> onshape_ids.BodyMap of the old bodies (onshape_id mode)


def _ref(ent, body_keys):
    """How to find ent again: ("keep", ent), ("remap", body_key, occ, sig) or
    ("remap_id", body_key, occ, sig, (kind, osid, frac))."""
    native = getattr(ent, "nativeObject", None) or ent
    occ = getattr(ent, "assemblyContext", None)
    body = getattr(native, "body", None)
    if body is not None:
        key = next((k for b, k in body_keys if b == body), None)
        if key is not None:
            sig = signature(native)
            bm = _maps.get(key) if MODE == "onshape_id" else None
            osid = bm.ref(native) if bm else None
            if osid:
                return ("remap_id", key, occ, sig, osid)
            if sig:
                if MODE == "onshape_id":
                    log("osid: %s has no Onshape ID; using geometry" % sig["kind"])
                return ("remap", key, occ, sig)
            return ("lost",)
    return ("keep", ent)


def snapshot(design, body_keys, maps=None):
    """Record CAM selections that touch the given bodies.

    body_keys: [(BRepBody, key)] for the (native) bodies about to be updated.
    Bodies are compared with ==; entity tokens are not stable enough.
    maps: {key: onshape_ids.BodyMap} for the old bodies, used in onshape_id mode.
    Returns a list of entries to pass to remap() after the update.
    """
    _maps.clear()
    _maps.update(maps or {})
    cam = _cam(design)
    if not cam:
        return []
    entries = []
    for owner in _owners(cam):
        params = owner.parameters
        for i in range(params.count):
            p = params.item(i)
            try:
                val = p.value
            except Exception:
                continue
            contours = adsk.cam.CadContours2dParameterValue.cast(val)
            objects = adsk.cam.CadObjectParameterValue.cast(val)
            try:
                if contours:
                    cs = contours.getCurveSelections()
                    sels = [_typed(cs.item(j)) for j in range(cs.count)]
                    groups = [[_ref(e, body_keys) for e in (sel.inputGeometry or [])]
                              for sel in sels]
                    resolved = []
                    for sel in sels:
                        try:
                            resolved.append([_ref(e, body_keys) for e in (sel.value or [])])
                        except Exception:
                            resolved.append([])
                    settings = [_settings(sel) for sel in sels]
                    types = [type(sel).__name__ for sel in sels]
                    dirs = [_path_ends(sel) for sel in sels]
                    kind = "contours"
                elif objects:
                    groups = [[_ref(e, body_keys) for e in (objects.value or [])]]
                    settings = [{}]
                    types = [None]
                    resolved = [[]]
                    dirs = [None]
                    kind = "objects"
                else:
                    continue
            except Exception:
                continue
            if any(r[0] != "keep" for g in groups for r in g):
                entries.append({"owner": owner, "param": p.name, "kind": kind,
                                "groups": groups, "settings": settings, "types": types,
                                "resolved": resolved, "dirs": dirs})
                for j, g in enumerate(groups):
                    log("CAM before: %s/%s sel %d (%s): %d entities, %s, input at %s, resolved %s,"
                        " runs %s"
                        % (owner.name, p.name, j, types[j], len(g), settings[j],
                           [_where(r) for r in g], [_where(r) for r in resolved[j]],
                           _fmt_dir(dirs[j])))
    return entries


def _where(r):
    """Short description of a recorded reference for the log."""
    if r[0] not in ("remap", "remap_id"):
        return r[0]
    sig = r[3]
    p = sig.get("mid") or sig.get("c") or sig.get("p")
    out = "%s(%.1f,%.1f,%.1f)" % ((sig["kind"],) + tuple(10 * v for v in p))  # mm
    if r[0] == "remap_id":
        out += "#%s" % r[4][1] + ("@%.2f" % r[4][2] if r[4][2] is not None else "")
    return out


_CREATE = {
    "ChainSelection": "createNewChainSelection",
    "FaceContourSelection": "createNewFaceContourSelection",
    "PocketSelection": "createNewPocketSelection",
    "SilhouetteSelection": "createNewSilhouetteSelection",
    "SketchSelection": "createNewSketchSelection",
    "PocketRecognitionSelection": "createNewPocketRecognitionSelection",
}


def _apply_contours(p, entry, groups, resolved, label):
    """Put the remapped geometry back into a contour parameter.

    Fusion re-chains the input when it is applied through the API; an open
    chain whose input is the same edge twice (start = end) comes back as the
    whole outline. So try several inputs and keep the first whose result is
    no bigger than what was there before. If none works, clear the selection
    so no wrong toolpath gets generated. Returns the strategy name or None.
    """
    settings, types = entry["settings"], entry["types"]
    wanted = [max(len(g), len(r or [])) for g, r in zip(groups, resolved)]
    attempts = [
        ("in place", groups, False),
        ("fresh", groups, False),
        ("fresh, duplicates removed", [_dedupe(g) for g in groups], False),
    ]
    if all(r for r in resolved):
        attempts.append(("fresh, resolved edges", resolved, False))
    if any("isOpen" in st for st in settings):
        attempts += [("fresh, duplicates removed, isOpen flipped",
                      [_dedupe(g) for g in groups], True)]
        if all(r for r in resolved):
            attempts.append(("fresh, resolved edges, isOpen flipped", resolved, True))
    for strategy, geo, flip in attempts:
        try:
            val = adsk.cam.CadContours2dParameterValue.cast(p.value)
            cs = val.getCurveSelections()
            if strategy == "in place":
                if cs.count != len(geo):
                    continue
                for j, g in enumerate(geo):
                    sel = _typed(cs.item(j))
                    sel.inputGeometry = g
                    _restore(sel, settings[j])
            else:
                cs.clear()
                for j, g in enumerate(geo):
                    sel = getattr(cs, _CREATE.get(types[j], "createNewChainSelection"))()
                    st = dict(settings[j])
                    if flip and "isOpen" in st:
                        st["isOpen"] = not st["isOpen"]
                    _restore(sel, st)
                    sel.inputGeometry = g
                    _restore(sel, st)
            val.applyCurveSelections(cs)
        except Exception as e:
            log("CAM %s: '%s' failed: %s" % (label, strategy, e))
            continue
        after = adsk.cam.CadContours2dParameterValue.cast(p.value).getCurveSelections()
        counts = []
        for j in range(after.count):
            sel = _typed(after.item(j))
            counts.append(len(sel.inputGeometry or []))
            log("CAM %s: '%s' sel %d -> %d entities (wanted <= %d), %s%s"
                % (label, strategy, j, counts[-1], wanted[j] if j < len(wanted) else -1,
                   _settings(sel), " warning: " + sel.warning if sel.hasWarning else ""))
        if len(counts) == len(wanted) and all(0 < c <= w for c, w in zip(counts, wanted)):
            _fix_direction(p, entry, label)
            return strategy
    log("CAM %s: no strategy worked" % label)
    return None


def _disable(entry, label):
    """Empty a selection that could not be re-linked.

    After the swap Fusion keeps such references alive but on the wrong
    geometry, so leaving them would cut the wrong place. An empty contour
    selection is refused, so contours get one selection with no geometry:
    Fusion then makes no toolpath and flags the operation ("missing
    selections to machine"). The operation itself is left as it was.
    Returns a short note for the summary.
    """
    try:
        p = entry["owner"].parameters.itemByName(entry["param"])
        if entry["kind"] == "contours":
            val = adsk.cam.CadContours2dParameterValue.cast(p.value)
            cs = val.getCurveSelections()
            cs.clear()
            kind = (entry["types"] or [None])[0]
            getattr(cs, _CREATE.get(kind, "createNewChainSelection"))()
            val.applyCurveSelections(cs)
            after = adsk.cam.CadContours2dParameterValue.cast(p.value).getCurveSelections()
            left = sum(len(_typed(after.item(j)).inputGeometry or []) for j in range(after.count))
        else:
            adsk.cam.CadObjectParameterValue.cast(p.value).value = []
            left = len(adsk.cam.CadObjectParameterValue.cast(p.value).value or [])
        if left == 0:
            log("CAM %s: selection emptied" % label)
            return "selection emptied"
        log("CAM %s: emptying left %d entities" % (label, left))
    except Exception as e:
        log("CAM %s: could not empty selection: %s" % (label, e))
    return "could NOT be emptied: check it before machining"


def _fmt_dir(d):
    if not d:
        return "?"
    return "(%.1f,%.1f,%.1f)->(%.1f,%.1f,%.1f)" % tuple(10 * v for v in d[0] + d[1])  # mm


def _fix_direction(p, entry, label):
    """Flip isReverted on open chains that now run the other way, so the tool
    stays on the same side of the contour as before the update."""
    val = adsk.cam.CadContours2dParameterValue.cast(p.value)
    cs = val.getCurveSelections()
    flipped = False
    for j in range(min(cs.count, len(entry["dirs"]))):
        sel = _typed(cs.item(j))
        now = _path_ends(sel)
        log("CAM %s sel %d: ran %s, now runs %s"
            % (label, j, _fmt_dir(entry["dirs"][j]), _fmt_dir(now)))
        if _reversed(entry["dirs"][j], now) and hasattr(sel, "isReverted"):
            sel.isReverted = not sel.isReverted
            flipped = True
    if not flipped:
        return
    val.applyCurveSelections(cs)
    after = adsk.cam.CadContours2dParameterValue.cast(p.value).getCurveSelections()
    for j in range(min(after.count, len(entry["dirs"]))):
        sel = _typed(after.item(j))
        log("CAM %s sel %d: flipped isReverted to %s; now runs %s"
            % (label, j, getattr(sel, "isReverted", "?"), _fmt_dir(_path_ends(sel))))


_new_maps = {}  # body key -> onshape_ids.BodyMap of the new bodies


def _resolve(refs, new_bodies):
    """Entities for recorded references, or None if any is not found."""
    out = []
    for r in refs:
        if r[0] == "keep":
            out.append(r[1])
            continue
        if r[0] == "lost":
            return None
        key, occ, sig = r[1], r[2], r[3]
        body = new_bodies.get(key)
        if r[0] == "remap_id":
            bm = _new_maps.get(key)
            ent = bm.find(r[4]) if bm else None
            if ent is None:
                log("osid: %s not on the new body" % _where(r))
                return None
            now = signature(ent)
            log("osid: %s found; geometry %s" % (_where(r), "unchanged" if matches(sig, now)
                                                else "CHANGED (now %s)" % _where(("remap", key, occ, now))))
        else:
            ent = _find(sig, body) if body else None
        if ent is None:
            return None
        out.append(ent.createForAssemblyContext(occ) if occ else ent)
    return out


def _dedupe(ents):
    out = []
    for e in ents:
        if not any(e == o for o in out):
            out.append(e)
    return out


def remap(entries, new_bodies, new_maps=None):
    """Set recorded selections again on the updated bodies.

    new_bodies: {key: BRepBody} (native result bodies after the update).
    Returns (fixed, broken): lists of "Operation (parameter)" labels.
    """
    fixed, broken = [], []
    _new_maps.clear()
    _new_maps.update(new_maps or {})
    if MODE == "off":
        log("CAM remap is off; leaving selections as Fusion left them")
        return fixed, broken
    for entry in entries:
        label = "%s (%s)" % (entry["owner"].name, entry["param"])
        ok = False
        try:
            groups = [_resolve(g, new_bodies) for g in entry["groups"]]
            if all(g is not None for g in groups):
                p = entry["owner"].parameters.itemByName(entry["param"])
                if entry["kind"] == "contours":
                    resolved = [_resolve(g, new_bodies) if g else None for g in entry["resolved"]]
                    strategy = _apply_contours(p, entry, groups, resolved, label)
                    if strategy:
                        log("CAM %s: re-linked using '%s'" % (label, strategy))
                        ok = True
                else:
                    adsk.cam.CadObjectParameterValue.cast(p.value).value = groups[0]
                    ok = True
        except Exception as e:
            log("CAM %s: re-link failed: %s" % (label, e))
        if ok:
            fixed.append(label)
        else:
            broken.append("%s: %s" % (label, _disable(entry, label)))
    return fixed, broken


def probe(entries, when):
    """Log whether each recorded selection still points at live geometry,
    without changing anything: shows what Fusion kept on its own."""
    for entry in entries:
        label = "%s (%s)" % (entry["owner"].name, entry["param"])
        try:
            p = entry["owner"].parameters.itemByName(entry["param"])
            if entry["kind"] == "contours":
                cs = adsk.cam.CadContours2dParameterValue.cast(p.value).getCurveSelections()
                ents = [e for j in range(cs.count) for e in (_typed(cs.item(j)).inputGeometry or [])]
            else:
                ents = list(adsk.cam.CadObjectParameterValue.cast(p.value).value or [])
            live = [e for e in ents if e is not None and e.isValid]
            before = [r[3] for g in entry["groups"] for r in g if r[0] in ("remap", "remap_id")]
            same, moved = 0, []
            for e in live:
                sig = signature(getattr(e, "nativeObject", None) or e)
                if sig and any(matches(b, sig) for b in before):
                    same += 1
                elif sig:
                    moved.append(_where(("remap", None, None, sig)))
            log("CAM probe %s: %s: %d references (had %d), %d live, %d on the same geometry "
                "as before%s" % (when, label, len(ents), sum(len(g) for g in entry["groups"]),
                                len(live), same,
                                ("; elsewhere: %s" % moved[:6]) if moved else ""))
        except Exception as e:
            log("CAM probe %s: %s: %s" % (when, label, e))


_future = None  # keep the GenerateToolpathFuture alive while Fusion works


def regenerate(design):
    """Start regenerating out-of-date toolpaths (in the background).

    Returns the number of operations Fusion queued, or None without CAM.
    """
    global _future
    cam = _cam(design)
    if not cam or cam.allOperations.count == 0:
        return None
    _future = cam.generateAllToolpaths(True)  # skip toolpaths that are still valid
    try:
        return _future.numberOfOperations
    except Exception:
        return -1
