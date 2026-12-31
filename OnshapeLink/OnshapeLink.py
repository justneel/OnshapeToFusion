# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Neel
"""OnshapeLink: link Onshape parts into a Fusion design and update them in place.

Each linked Onshape part lives in its own Fusion component, inside a Base
Feature. "Update from Onshape" re-exports the parts and swaps the geometry
with BaseFeature.updateBody(), so the Fusion body stays the same object and
CAM setups and toolpaths that reference it are kept (regenerate them after).
"""

import importlib
import json
import math
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback

import adsk.core
import adsk.fusion

from . import cam_remap
from . import onshape_client as osc
from . import onshape_ids
from . import devchannel  # never reloaded: it drives reloads (see devchannel.py)

# Fusion re-runs this file when the add-in restarts but keeps imported
# submodules cached, so reload the client to pick up code changes.
importlib.reload(osc)
importlib.reload(onshape_ids)
importlib.reload(cam_remap)
cam_remap.log = osc.log
onshape_ids.log = osc.log

ATTR_GROUP = "OnshapeLink"
ATTR_DOC = "document"  # legacy (v0.1): on the Design: {host, did, wvm, wvmid}
ATTR_LINK = "link"  # on each BaseFeature: {host, did, wvm, wvmid, eid, partId, name, studio}
ATTR_TOPO = "topo"  # on each BaseFeature: Onshape topology (IDs) of the current geometry

# How CAM selections are found again after an update; see cam_remap.MODE.
# Prototype: Onshape IDs, with geometry matching off. Override with
# "cam_match" in ~/.onshape_fusion/config.json ("geometry", "onshape_id", "off").
CAM_MATCH = "onshape_id"
DOC_KEYS = ("host", "did", "wvm", "wvmid")

CMD_LINK = "OnshapeLink_Link"
CMD_UPDATE = "OnshapeLink_Update"
CMD_DO_LINK = "OnshapeLink_DoLink"  # hidden; run by the picker palette
PALETTE_ID = "OnshapeLink_Picker"
REPLY_EVENT = "OnshapeLink_Reply"  # custom event: background thread -> main thread
UPDATE_EVENT = "OnshapeLink_Update_Progress"
CMD_APPLY_UPDATE = "OnshapeLink_ApplyUpdate"  # hidden; swaps geometry after export
CMD_UNLINK = "OnshapeLink_Unlink"  # dialog to unlink parts
CMD_KEYS = "OnshapeLink_Keys"  # dialog to enter the Onshape API keys
KEYS_URL = "https://dev-portal.onshape.com/keys"
PANEL_ID = "OnshapeLink_Panel"
DESIGN_WS = "FusionSolidEnvironment"
CAM_WS = "CAMEnvironment"

_app = None
_ui = None
_handlers = []  # keep event handlers alive


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _design():
    doc = _app.activeDocument
    if not doc:
        raise osc.OnshapeError("Open a Fusion design first.")
    # Not itemByProductType(): it raises when there is none (see cam_remap._cam).
    products = doc.products
    design = None
    for i in range(products.count):
        design = adsk.fusion.Design.cast(products.item(i))
        if design:
            break
    if not design:
        raise osc.OnshapeError("The active document has no design.")
    if design.designType != adsk.fusion.DesignTypes.ParametricDesignType:
        raise osc.OnshapeError(
            "OnshapeLink needs a parametric design (with timeline). "
            "Turn on 'Capture Design History' for this design first.")
    return design


def _links(design):
    """[(BaseFeature, link_dict)] for every linked part still in the design."""
    legacy = design.attributes.itemByName(ATTR_GROUP, ATTR_DOC)
    legacy = json.loads(legacy.value) if legacy else {}
    out = []
    for attr in design.findAttributes(ATTR_GROUP, ATTR_LINK):
        bf = adsk.fusion.BaseFeature.cast(attr.parent)
        if bf and bf.isValid:
            link = json.loads(attr.value)
            for k in DOC_KEYS:
                link.setdefault(k, legacy.get(k))
            out.append((bf, link))
    return out


def _doc_key(d):
    return tuple(d[k] for k in DOC_KEYS)


def _extent_cm(bodies):
    lo = [min(b.boundingBox.minPoint.asArray()[i] for b in bodies) for i in range(3)]
    hi = [max(b.boundingBox.maxPoint.asArray()[i] for b in bodies) for i in range(3)]
    return [h - l for l, h in zip(lo, hi)]


def _bodies_from_file(path, name):
    """Read an exported ACIS (.sat) file into TemporaryBRepBody objects.

    Fusion's reader ignores the unit in the SAT header and takes the numbers
    as cm, Fusion's internal unit. Onshape writes mm, so scale by the header's
    mm-per-unit / 10.
    """
    tbm = adsk.fusion.TemporaryBRepManager.get()
    bodies = tbm.createFromFile(path)
    result = [bodies.item(i) for i in range(bodies.count)] if bodies else []
    if not result:
        raise osc.OnshapeError("Fusion could not read the geometry Onshape exported for %s." % name)
    scale = osc.sat_mm_per_unit(path) / 10.0
    if abs(scale - 1.0) > 1e-9:
        m = adsk.core.Matrix3D.create()
        for i in range(3):
            m.setCell(i, i, scale)
        for body in result:
            if not tbm.transform(body, m):
                raise osc.OnshapeError("Could not scale %s to the right units." % name)
    size = _extent_cm(result)
    osc.log("import %s: scaled by %g, size %.1f x %.1f x %.1f mm"
            % ((name, scale) + tuple(10 * v for v in size)))
    return result


def _shape(body):
    """Numbers describing a body's geometry (cm): its faces, edges and vertices."""
    out = [("body", body.faces.count, body.edges.count, body.vertices.count),
           (body.area, body.volume)]
    for f in body.faces:
        box = f.boundingBox
        out += [("face", f.geometry.surfaceType), (f.area,), f.centroid.asArray(),
                box.minPoint.asArray(), box.maxPoint.asArray()]
    for e in body.edges:
        ev = e.evaluator
        _, a, b = ev.getEndPoints()
        _, t0, t1 = ev.getParameterExtents()
        _, mid = ev.getPointAtParameter((t0 + t1) / 2.0)
        out += [("edge", e.geometry.curveType), (e.length,), a.asArray(), mid.asArray(),
                b.asArray()]
    out += [v.geometry.asArray() for v in body.vertices]
    return out


def _same_shape(a, b):
    """True if two _shape() results match to within 0.0001 mm."""
    def same(x, y):
        if isinstance(x, float) or isinstance(y, float):
            return math.isclose(x, y, rel_tol=1e-7, abs_tol=1e-5)
        return x == y

    return len(a) == len(b) and all(
        len(p) == len(q) and all(same(x, y) for x, y in zip(p, q)) for p, q in zip(a, b))


def _already_imported(bf, new_bodies):
    """True if the base feature already holds exactly this geometry.

    Its source bodies are what was imported, before later features (such as a
    Move) changed them. If in doubt the answer is False: the part is swapped.
    """
    try:
        old = list(bf.sourceBodies)
        return len(old) == len(new_bodies) and all(
            _same_shape(_shape(o), _shape(n)) for o, n in zip(old, new_bodies))
    except Exception:
        osc.log("could not compare %s with Onshape: %s" % (bf.name, traceback.format_exc()))
        return False


def _is_part_design(design):
    """Fusion "Part" designs hold a single component, so no child components."""
    try:
        return design.designIntent == adsk.fusion.DesignIntentTypes.PartDesignIntentType
    except Exception:  # older Fusion without design intents
        return False


def _with_design_workspace(fn):
    """Run fn() in the Design workspace, then return to the previous one."""
    ws = _ui.activeWorkspace
    prev = ws.id if ws else None
    if prev != DESIGN_WS:
        _ui.workspaces.itemById(DESIGN_WS).activate()
    try:
        return fn()
    finally:
        if prev and prev != DESIGN_WS:
            w = _ui.workspaces.itemById(prev)
            if w:
                w.activate()


def _report_error(e):
    if devchannel.finish(ok=False, error=_error_text(e) if isinstance(e, osc.OnshapeError)
                         else traceback.format_exc()):
        return
    if isinstance(e, osc.MissingKeys):
        _open_keys()
    elif isinstance(e, osc.OnshapeError):
        _ui.messageBox(str(e), "OnshapeLink")
    else:
        _ui.messageBox("OnshapeLink failed:\n" + traceback.format_exc(), "OnshapeLink")


def _name_bodies(bf, name):
    bodies = bf.bodies
    for i in range(bodies.count):
        bodies.item(i).name = name if bodies.count == 1 else "%s (%d)" % (name, i + 1)


# ---------------------------------------------------------------------------
# Link: an HTML palette to pick a document and parts, then a hidden command
# that does the import (so it is one undoable step).
# ---------------------------------------------------------------------------
_doc_list = None  # osc.DocumentList behind the open picker
_exports = {}  # finished exports waiting for the palette to import or discard them
_pending_link = None  # {"doc": {...}, "parts": [...]} handed from palette to command


def _show_picker():
    pal = _ui.palettes.itemById(PALETTE_ID)
    if pal:
        pal.isVisible = True
        pal.sendInfoToHTML("open", "")
        return
    html = os.path.join(os.path.dirname(os.path.abspath(__file__)), "picker", "picker.html")
    args = (PALETTE_ID, "Link Onshape Parts", html, True, True, True, 460, 660)
    try:
        pal = _ui.palettes.add(*args, True)  # True = Qt web browser
    except Exception:
        pal = _ui.palettes.add(*args)
    pal.dockingState = adsk.core.PaletteDockingStates.PaletteDockStateFloating
    h = PickerMessage()
    pal.incomingFromHTML.add(h)
    _handlers.append(h)


def _hide_picker():
    pal = _ui.palettes.itemById(PALETTE_ID)
    if pal:
        pal.isVisible = False


class PickerMessage(adsk.core.HTMLEventHandler):
    """Requests from picker.html.

    Anything that talks to Onshape runs on a background thread so Fusion stays
    responsive: the handler answers {"pending": true} at once, and the result
    is sent back later through a custom event as a "reply" message.
    """

    def notify(self, args):
        args = adsk.core.HTMLEventArgs.cast(args)
        try:
            data = json.loads(args.data or "{}")
            req = data.pop("_req", None)
            result = self.handle(args.action, data)
            if callable(result):
                threading.Thread(target=_run_async, args=(req, args.action, result),
                                 daemon=True).start()
                result = {"pending": True}
            args.returnData = json.dumps(result)
        except Exception as e:
            args.returnData = json.dumps({"error": _error_text(e)})

    def handle(self, action, data):
        """Return a dict (answered now) or a function (run in the background).

        Fusion API calls must stay on the main thread, so they happen here,
        before the background part starts.
        """
        global _pending_link, _doc_list
        if action == "recentDocs":
            docs = _doc_list = osc.DocumentList(osc.OnshapeClient.from_config())
            linked = sorted({l["did"] for _, l in _safe_links()})

            return lambda: {"docs": docs.load(newer_than=data.get("since")),
                            "linkedDocs": linked}
        if action == "allDocs":
            # Only asked for once you search: it can take many Onshape calls.
            docs = _doc_list or osc.DocumentList(osc.OnshapeClient.from_config())
            return lambda: {"docs": docs.load()}
        if action == "parts":
            client = osc.OnshapeClient.from_config()
            linked = [[l["eid"], l["partId"]] for _, l in _safe_links() if l["did"] == data["did"]]
            return lambda: {"studios": client.list_all(data["did"], data["wvm"], data["wvmid"]),
                            "linked": linked}
        if action == "link":
            # 1) Export from Onshape in the background (the panel shows progress).
            _design()  # fail early, inside the palette, if there is no usable design
            d = data["doc"]
            doc = {"host": "cad.onshape.com", "did": d["did"], "wvm": d["wvm"],
                   "wvmid": d["wvmid"], "name": d.get("name", "")}
            parts = []
            for p in data["parts"]:
                part = {k: doc[k] for k in DOC_KEYS}
                part.update(eid=p["eid"], partId=p["partId"], name=p["name"], studio=p["studio"])
                parts.append(part)
            client = osc.OnshapeClient.from_config(doc["host"])

            def work():
                tmp = tempfile.mkdtemp(prefix="onshapelink_")
                try:
                    paths, details = client.export_with_ids(
                        doc["did"], doc["wvm"], doc["wvmid"], parts, tmp)
                except Exception:
                    shutil.rmtree(tmp, ignore_errors=True)
                    raise
                _exports[tmp] = {"doc": doc, "parts": parts, "paths": paths, "tmp": tmp,
                                 "details": details}
                return {"exported": len(parts), "job": tmp}
            return work
        if action == "import":
            # 2) Bring the exported files into the design, as one undoable command.
            _pending_link = _exports.pop(data["job"], None)
            _ui.commandDefinitions.itemById(CMD_DO_LINK).execute()
            return {"ok": True}
        if action == "discard":
            # Cancelled during the export.
            job = _exports.pop(data["job"], None)
            if job:
                shutil.rmtree(job["tmp"], ignore_errors=True)
            return {"ok": True}
        if action == "close":
            _hide_picker()
            return {"ok": True}
        raise osc.OnshapeError("Unknown request: " + action)


def _error_text(e):
    return str(e) if isinstance(e, osc.OnshapeError) else "%s: %s" % (type(e).__name__, e)


def _run_async(req, action, work):
    """Background thread: run work() and hand the result to the main thread."""
    t0 = time.time()
    try:
        reply = {"_req": req, "result": work()}
    except Exception as e:
        reply = {"_req": req, "error": _error_text(e)}
    osc.log("panel %s took %.2fs%s" % (action, time.time() - t0,
                                      " (error: %s)" % reply["error"] if "error" in reply else ""))
    _app.fireCustomEvent(REPLY_EVENT, json.dumps(reply))  # thread-safe


class ReplyReady(adsk.core.CustomEventHandler):
    """Main thread: forward a background result to the palette."""

    def notify(self, args):
        pal = _ui.palettes.itemById(PALETTE_ID)
        if pal:
            pal.sendInfoToHTML("reply", args.additionalInfo)


def _safe_links():
    try:
        return _links(_design())
    except Exception:
        return []


class LinkCreated(adsk.core.CommandCreatedEventHandler):
    """Toolbar button: just opens the picker palette."""

    def notify(self, args):
        cmd = args.command
        cmd.isAutoExecute = True
        h = LinkOpen()
        cmd.execute.add(h)
        _handlers.append(h)


class LinkOpen(adsk.core.CommandEventHandler):
    def notify(self, args):
        try:
            _design()
            try:
                osc.load_config()
            except osc.MissingKeys:
                _open_keys(then_link=True)
                return
            _show_picker()
        except Exception as e:
            _report_error(e)


class DoLinkCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        cmd = args.command
        cmd.isAutoExecute = True
        h = DoLinkExecute()
        cmd.execute.add(h)
        _handlers.append(h)


class DoLinkExecute(adsk.core.CommandEventHandler):
    def notify(self, args):
        global _pending_link
        job, _pending_link = _pending_link, None
        if not job:
            _notify_picker("linked", {"error": "Nothing to import. Try Link again."})
            return
        try:
            n = _with_design_workspace(lambda: _link(job))
            _notify_picker("linked", {"count": n})
        except Exception as e:
            osc.log("link failed: " + traceback.format_exc())
            _notify_picker("linked", {"error": _error_text(e)})
        finally:
            shutil.rmtree(job["tmp"], ignore_errors=True)


def _notify_picker(action, data):
    pal = _ui.palettes.itemById(PALETTE_ID)
    if pal:
        pal.sendInfoToHTML(action, json.dumps(data))
    elif "error" in data:
        _ui.messageBox(data["error"], "OnshapeLink")


def _link(job):
    """Add each exported part as a Base Feature. Returns the number linked."""
    design = _design()
    root = design.rootComponent
    single = _is_part_design(design)  # Part design: bodies go in the root
    for part in job["parts"]:
        key = (part["eid"], part["partId"])
        bodies = _bodies_from_file(job["paths"][key], part["name"])
        if single:
            comp = root
        else:
            occ = root.occurrences.addNewComponent(adsk.core.Matrix3D.create())
            comp = occ.component
            comp.name = part["name"]
        bf = comp.features.baseFeatures.add()
        bf.startEdit()
        for b in bodies:
            comp.bRepBodies.add(b, bf)
        bf.finishEdit()
        bf.name = "Onshape: " + part["name"]
        _name_bodies(bf, part["name"])
        bf.attributes.add(ATTR_GROUP, ATTR_LINK, json.dumps(part))
        _save_topology(bf, job["details"].get(key))
    return len(job["parts"])


def _save_topology(bf, details):
    """Remember Onshape's topology (IDs) for the geometry just imported."""
    if details:
        bf.attributes.add(ATTR_GROUP, ATTR_TOPO, json.dumps(details))


def _saved_topology(bf):
    attr = bf.attributes.itemByName(ATTR_GROUP, ATTR_TOPO)
    return json.loads(attr.value) if attr else None


def _old_maps(targets, topos):
    """{body key: BodyMap} for the current bodies, from the saved topology.

    topos: the saved topology for each target, with its IDs brought up to date.

    A body key is (index in targets, body index). The part's own ID is not
    enough: a copied component links to the same part.
    """
    maps = {}
    for n, (bf, l) in enumerate(targets):
        details = topos[n]
        if not details:
            osc.log("osid: %s has no saved Onshape IDs (linked before they were saved); "
                    "its selections use geometry this time" % l["name"])
            continue
        for i in range(bf.bodies.count):
            maps[(n, i)] = onshape_ids.BodyMap(bf.bodies.item(i), details)
    return maps


class _Timer:
    """Logs how long each main-thread step of an update takes."""

    def __init__(self, what):
        self.what, self.t0 = what, time.time()
        self.last, self.steps = self.t0, []

    def step(self, name):
        now = time.time()
        self.steps.append("%s %.2fs" % (name, now - self.last))
        self.last = now

    def done(self):
        osc.log("%s took %.2fs: %s" % (self.what, time.time() - self.t0, ", ".join(self.steps)))


# ---------------------------------------------------------------------------
# API keys dialog: stores the keys in ~/.onshape_fusion/config.json
# ---------------------------------------------------------------------------
_link_after_keys = False  # reopen the picker once keys are saved


def _open_keys(then_link=False):
    global _link_after_keys
    _link_after_keys = then_link
    _ui.commandDefinitions.itemById(CMD_KEYS).execute()


class KeysCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            cmd = args.command
            cmd.okButtonText = "Save"
            try:
                cfg = osc.read_config()
            except osc.OnshapeError:
                cfg = {}
            inputs = cmd.commandInputs
            inputs.addTextBoxCommandInput(
                "keys_help", "",
                'Create an API key with <b>Read</b> permission at '
                '<a href="%s">%s</a>, then paste both parts here. '
                'They are saved for your user account only.' % (KEYS_URL, KEYS_URL),
                3, True)
            inputs.addStringValueInput("access_key", "Access key", cfg.get("access_key", ""))
            secret = inputs.addStringValueInput("secret_key", "Secret key",
                                                cfg.get("secret_key", ""))
            secret.isPassword = True
            for h, event in ((KeysValidate(), cmd.validateInputs), (KeysExecute(), cmd.execute),
                             (KeysClosed(), cmd.destroy)):
                event.add(h)
                _handlers.append(h)
        except Exception as e:
            _report_error(e)


def _key_inputs(inputs):
    return tuple(adsk.core.StringValueCommandInput.cast(inputs.itemById(i)).value.strip()
                 for i in ("access_key", "secret_key"))


class KeysValidate(adsk.core.ValidateInputsEventHandler):
    def notify(self, args):
        args.areInputsValid = all(_key_inputs(args.inputs))


class KeysExecute(adsk.core.CommandEventHandler):
    def notify(self, args):
        global _link_after_keys
        link, _link_after_keys = _link_after_keys, False
        try:
            access, secret = _key_inputs(args.command.commandInputs)
            try:
                who = osc.OnshapeClient(access, secret).whoami(timeout=15)
                msg = "Onshape API keys saved. Connected as %s." % who
            except osc.OnshapeError as e:
                osc.log("API key check failed: %s" % e)
                answer = _ui.messageBox(
                    "These keys did not work:\n%s\n\nSave them anyway?" % e, "OnshapeLink",
                    adsk.core.MessageBoxButtonTypes.YesNoButtonType,
                    adsk.core.MessageBoxIconTypes.WarningIconType)
                if answer != adsk.core.DialogResults.DialogYes:
                    return
                link, msg = False, None
            osc.save_keys(access, secret)
            osc.log("API keys saved")
            if link:
                _show_picker()
            elif msg:
                _ui.messageBox(msg, "OnshapeLink")
        except Exception as e:
            _report_error(e)


class KeysClosed(adsk.core.CommandEventHandler):
    """Saved or cancelled: don't open the picker the next time keys are saved."""

    def notify(self, args):
        global _link_after_keys
        _link_after_keys = False


# ---------------------------------------------------------------------------
# Update command: re-export every linked part and swap geometry in place
# ---------------------------------------------------------------------------
class UpdateCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        cmd = args.command
        cmd.isAutoExecute = True
        h = UpdateExecute()
        cmd.execute.add(h)
        _handlers.append(h)


class UpdateExecute(adsk.core.CommandEventHandler):
    """Button: check Onshape and export on a background thread (Fusion stays
    responsive, a progress dialog shows what is happening), then hand off to
    the hidden apply command to swap the geometry."""

    def notify(self, args):
        global _update_pd
        if _update_pd is not None:  # its dialog may be hidden; leave it alone
            _report_error(osc.OnshapeError("An update is already running."))
            return
        try:
            design = _design()
            links = _links(design)
            if not links:
                raise osc.OnshapeError(
                    "No linked Onshape parts here. Use 'Link Onshape Parts' first.")
            by_doc = {}
            for bf, l in links:
                topo = _saved_topology(bf)
                by_doc.setdefault(_doc_key(l), []).append(
                    dict(l, topo=topo, key=_link_key(l, topo)))
            jobs = [{"doc": dict(zip(DOC_KEYS, k)), "links": ls} for k, ls in by_doc.items()]
            clients = {k: osc.OnshapeClient.from_config(k[0]) for k in by_doc}
            _update_pd = _ui.createProgressDialog()
            _update_pd.cancelButtonText = "Hide"
            _update_pd.isBackgroundTranslucent = False
            # min/max must differ; progressValue stays 0 (the message carries the status).
            _update_pd.show("Updating from Onshape", "Checking Onshape for changes...", 0, 1)
            threading.Thread(target=_update_worker, args=(jobs, clients), daemon=True).start()
        except Exception as e:
            if _update_pd:
                _update_pd.hide()
                _update_pd = None
            _report_error(e)


_update_pd = None  # progress dialog while an update runs
_update_result = None  # handed from the worker thread to the apply command


def _link_key(l, topo):
    """Identifies a linked part. A part ID only means something together with
    the microversion it was read at."""
    return "|".join([str(l[k]) for k in DOC_KEYS + ("eid", "partId")]
                    + [str((topo or {}).get("mv"))])


def _resolve_links(client, doc, links):
    """Set each link's current part ID ("now", None if the part is gone) and
    bring the IDs in its saved topology up to date. Worker thread."""
    groups = {}
    for l in links:
        l["now"] = l["partId"]
        # Links made before IDs were saved have no microversion to translate
        # from, and a version or microversion never changes.
        if doc["wvm"] == "w" and l["topo"] and l["topo"].get("mv"):
            groups.setdefault((l["eid"], l["topo"]["mv"]), []).append(l)
    for (eid, mv), ls in groups.items():
        want = [l["partId"] for l in ls]
        for l in ls:
            want += onshape_ids.topology_ids(l["topo"])
        ids = client.translate_ids(doc["did"], doc["wvm"], doc["wvmid"], eid, mv, want)
        for l in ls:
            now = ids.get(l["partId"]) or []
            l["now"] = now[0] if len(now) == 1 else None
            l["topo"] = onshape_ids.translate_topology(l["topo"], ids)
            if l["now"] != l["partId"]:
                osc.log("update: %s is now part %s (was %s)" % (l["name"], now, l["partId"]))


def _changed_links(client, doc, links):
    """(links whose geometry may be out of date, the workspace's microversion).

    One Onshape call, or none for a version, which never changes. Worker thread.
    """
    mv = client.microversion(doc["did"], doc["wvmid"]) if doc["wvm"] == "w" else None

    def current(topo):
        # "exact" is missing on links saved before it existed, and False if
        # Onshape changed during the export: those are always exported again.
        return bool(topo and topo.get("exact")) and (mv is None or topo.get("mv") == mv)

    return [l for l in links if not current(l["topo"])], mv


def _update_progress(msg):
    _app.fireCustomEvent(UPDATE_EVENT, json.dumps({"type": "progress", "msg": msg}))


def _update_worker(jobs, clients):
    """Background thread: no Fusion API calls except fireCustomEvent."""
    global _update_result
    t0 = time.time()
    res = {"paths": {}, "names": {}, "details": {}, "part_ids": {}, "old_topo": {},
           "missing": [], "unchanged": 0, "errors": [], "tmp": None}
    try:
        res["tmp"] = tempfile.mkdtemp(prefix="onshapelink_")
        for job in jobs:
            doc = job["doc"]
            try:
                client = clients[_doc_key(doc)]
                links, mv = _changed_links(client, doc, job["links"])
                res["unchanged"] += len(job["links"]) - len(links)
                if not links:
                    continue
                # Only the linked Part Studios: the whole-document list can be slow.
                current = {}
                for eid in sorted({l["eid"] for l in links}):
                    current.update(client.studio_parts(doc["did"], doc["wvm"], doc["wvmid"], eid))
                # A deleted Part Studio has no parts, and no IDs to translate.
                live = {eid for eid, _ in current}
                _resolve_links(client, doc, [l for l in links if l["eid"] in live])
                todo = [l for l in links if (l["eid"], l.get("now")) in current]
                res["missing"] += [l["name"] for l in links
                                   if (l["eid"], l.get("now")) not in current]
                if not todo:
                    continue
                _update_progress("Exporting %d part(s) from Onshape..." % len(todo))
                items = {(l["eid"], l["now"]): {"eid": l["eid"], "partId": l["now"],
                                                "name": l["name"]} for l in todo}
                paths, details = client.export_with_ids(
                    doc["did"], doc["wvm"], doc["wvmid"], list(items.values()), res["tmp"],
                    mv=mv)
                for l in todo:
                    k = (l["eid"], l["now"])
                    res["paths"][l["key"]] = paths[k]
                    res["details"][l["key"]] = details.get(k)
                    res["names"][l["key"]] = current[k]["name"]
                    res["part_ids"][l["key"]] = l["now"]
                    res["old_topo"][l["key"]] = l["topo"]
            except Exception as e:
                osc.log("update export failed: %s" % _error_text(e))
                res["errors"].append(_error_text(e))
    except Exception as e:
        res["errors"].append(_error_text(e))
    finally:
        osc.log("update export took %.2fs" % (time.time() - t0))
        _update_result = res
        _app.fireCustomEvent(UPDATE_EVENT, json.dumps({"type": "done"}))


class UpdateEvent(adsk.core.CustomEventHandler):
    """Main thread: progress messages and completion from the worker."""

    def notify(self, args):
        global _update_pd
        msg = json.loads(args.additionalInfo)
        if msg["type"] == "progress" and _update_pd:
            _update_pd.message = msg["msg"]
        elif msg["type"] == "regen":
            try:
                n = cam_remap.regenerate(_design())
                osc.log("regenerating toolpaths: Fusion queued %s operation(s)" % n)
            except Exception:
                osc.log("regenerate failed: " + traceback.format_exc())
                _ui.messageBox("Could not regenerate toolpaths:\n" + traceback.format_exc(),
                               "OnshapeLink")
        elif msg["type"] == "done":
            # Close the dialog first: Fusion will not start a command while a
            # progress dialog is showing. The swap itself is quick.
            if _update_pd:
                _update_pd.hide()
                _update_pd = None
            _ui.commandDefinitions.itemById(CMD_APPLY_UPDATE).execute()


class ApplyUpdateCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        cmd = args.command
        cmd.isAutoExecute = True
        h = ApplyUpdateExecute()
        cmd.execute.add(h)
        _handlers.append(h)


class ApplyUpdateExecute(adsk.core.CommandEventHandler):
    def notify(self, args):
        global _update_pd, _update_result
        res, _update_result = _update_result, None
        try:
            if res and res["paths"]:
                _with_design_workspace(lambda: _apply_update(res))
            elif res:
                _apply_update(res)  # nothing to swap, just the summary
        except Exception as e:
            _report_error(e)
        finally:
            if _update_pd:
                _update_pd.hide()
                _update_pd = None
            if res and res["tmp"]:
                shutil.rmtree(res["tmp"], ignore_errors=True)


def _apply_update(res):
    design = _design()
    targets, keys = [], []
    for bf, l in _links(design):
        k = _link_key(l, _saved_topology(bf))
        if k in res["paths"]:
            targets.append((bf, l))
            keys.append(k)
    old_topos = [res["old_topo"].get(k) for k in keys]
    if res["paths"] and not targets:
        raise osc.OnshapeError(
            "The exported parts aren't linked in the active design, so nothing was updated. "
            "Switch back to the linked design and run Update from Onshape again.")

    try:
        cam_remap.MODE = osc.load_config().get("cam_match", CAM_MATCH)
    except Exception:
        cam_remap.MODE = CAM_MATCH
    osc.log("update: %d linked part(s) unchanged in Onshape" % res["unchanged"])
    osc.log("update: CAM matching mode is '%s'" % cam_remap.MODE)
    timer = _Timer("update on the main thread")

    # Swapping gives a body new faces and edges, which breaks timeline features
    # that refer to the old ones (Align, a sketch on a face). So leave a part
    # alone if its geometry is the same.
    changed, new_geometry = [], []
    for (bf, l), k, topo in zip(targets, keys, old_topos):
        try:
            bodies = _bodies_from_file(res["paths"][k], l["name"])
            if _already_imported(bf, bodies):
                osc.log("update: %s has the same geometry, left alone" % l["name"])
                _save_link(bf, l, res, k)
                res["unchanged"] += 1
                continue
        except Exception:
            bodies = None  # tried again, and reported, below
        changed.append((bf, l, k, topo))
        new_geometry.append(bodies)
    targets = [(bf, l) for bf, l, _, _ in changed]
    keys = [k for _, _, k, _ in changed]
    old_topos = [topo for _, _, _, topo in changed]
    timer.step("compare")

    maps = _old_maps(targets, old_topos) if cam_remap.MODE == "onshape_id" else {}

    # Remember what CAM selections point at before the geometry is replaced.
    body_keys = []
    for n, (bf, _) in enumerate(targets):
        for i in range(bf.bodies.count):
            body_keys.append((bf.bodies.item(i), (n, i)))
    try:
        snap = cam_remap.snapshot(design, body_keys, maps)
    except Exception:
        osc.log("CAM snapshot failed: " + traceback.format_exc())
        snap = []
    timer.step("snapshot")

    updated, failed = [], []
    swapped = set()  # indexes in targets that have the new geometry
    for n, (bf, l) in enumerate(targets):
        k = keys[n]
        try:
            bodies = new_geometry[n] or _bodies_from_file(res["paths"][k], l["name"])
            timer.step("read file")
            _swap_bodies(bf, bodies)
            swapped.add(n)
            timer.step("swap")
            _save_link(bf, l, res, k)
            _name_bodies(bf, l["name"])
            timer.step("attributes")
            updated.append(l["name"])
        except Exception as e:
            osc.log("update %s failed: %s" % (l["name"], traceback.format_exc()))
            failed.append("%s: %s" % (l["name"], e))

    # Point the CAM selections at the matching geometry on the new bodies.
    fixed, broken = [], []
    if snap:
        cam_remap.probe(snap, "after swap")
        timer.step("probe")
        new_bodies, new_maps = {}, {}
        for n, (bf, l) in enumerate(targets):
            # A part that failed to update still has its old geometry and IDs.
            d = res["details"].get(keys[n]) if n in swapped else old_topos[n]
            for i in range(bf.bodies.count):
                new_bodies[(n, i)] = bf.bodies.item(i)
                if d:
                    new_maps[(n, i)] = onshape_ids.BodyMap(bf.bodies.item(i), d)
        try:
            fixed, broken = cam_remap.remap(snap, new_bodies, new_maps)
        except Exception:
            osc.log("CAM remap failed: " + traceback.format_exc())
            broken = ["(could not re-link toolpath selections; see log)"]
        osc.log("CAM remap: %d fixed, %d need re-picking: %s" % (len(fixed), len(broken), broken))
        timer.step("remap")
        cam_remap.probe(snap, "after remap")
        timer.step("probe")
    timer.done()

    # Regenerate once this command has finished and the workspace is back:
    # a toolpath job started inside the command does not survive it.
    regen = bool(updated) and cam_remap._cam(design) is not None
    if regen:
        _app.fireCustomEvent(UPDATE_EVENT, json.dumps({"type": "regen"}))

    msg = "Updated %d part(s) from Onshape. (CAM matching: %s)" % (len(updated), cam_remap.MODE)
    if res["unchanged"]:
        msg += "\n\nAlready up to date: %d part(s)." % res["unchanged"]
    if res["missing"]:
        msg += "\n\nNo longer in Onshape (left unchanged):\n  " + "\n  ".join(res["missing"])
    if failed or res["errors"]:
        msg += "\n\nFailed:\n  " + "\n  ".join(failed + res["errors"])
    if fixed:
        msg += "\n\nToolpath selections re-linked: %d." % len(fixed)
    if broken:
        msg += ("\n\nThese selections are on geometry that changed, so they were emptied "
                "to keep them from cutting the wrong place (Fusion shows a warning and "
                "makes no toolpath). Re-pick them:\n  "
                + "\n  ".join(broken))
    if regen:
        msg += "\n\nOut-of-date toolpaths will regenerate when you close this message."
    if not devchannel.finish(ok=True, summary=msg, fixed=fixed, broken=broken,
                             updated=updated, failed=failed + res["errors"]):
        _ui.messageBox(msg, "OnshapeLink")


def _save_link(bf, l, res, k):
    """Store a part's current name, ID and topology after an update."""
    name = res["names"].get(k, l["name"])
    if name != l["name"]:
        _name_bodies(bf, name)
    l["name"], l["partId"] = name, res["part_ids"][k]
    bf.attributes.add(ATTR_GROUP, ATTR_LINK, json.dumps(l))
    _save_topology(bf, res["details"].get(k))


def _swap_bodies(bf, new_bodies):
    """Replace the base feature's bodies, keeping existing body identities."""
    bf.startEdit()
    try:
        # In edit mode, bodies returns the base feature's source bodies.
        src = bf.bodies
        old = [src.item(i) for i in range(src.count)]
        comp = bf.parentComponent
        for i, nb in enumerate(new_bodies):
            if i < len(old):
                if not bf.updateBody(old[i], nb):
                    raise osc.OnshapeError("Fusion refused to update the body.")
            else:
                comp.bRepBodies.add(nb, bf)
        for extra in old[len(new_bodies):]:
            extra.deleteMe()
    finally:
        bf.finishEdit()


# ---------------------------------------------------------------------------
# Unlink command: tick parts to disconnect from Onshape. The geometry stays.
# ---------------------------------------------------------------------------
def _link_labels(links):
    """A distinct label for each linked part, from its body's name in Fusion."""
    out = []
    for bf, l in links:
        try:
            name = bf.bodies.item(0).name
        except Exception:  # e.g. the body was joined into another one
            name = l["name"]
        label, n = name, 2
        while label in out:
            label, n = "%s #%d" % (name, n), n + 1
        out.append(label)
    return out


class UnlinkCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        cmd = args.command
        try:
            links = _links(_design())
            if not links:
                raise osc.OnshapeError("No linked Onshape parts in this design.")
            links = list(zip(_link_labels(links), links))
            cmd.okButtonText = "Unlink"
            inputs = cmd.commandInputs
            inputs.addTextBoxCommandInput(
                "unlink_help", "",
                "Tick the parts to unlink. They stay in this design, but Update from "
                "Onshape no longer changes them.", 3, True)
            for i, (label, _) in enumerate(links):
                inputs.addBoolValueInput("part%d" % i, label, True, "", False)
            for h, event in ((UnlinkValidate(), cmd.validateInputs),
                             (UnlinkExecute(links), cmd.execute)):
                event.add(h)
                _handlers.append(h)
        except Exception as e:
            cmd.isAutoExecute = True  # nothing to ask, so no empty dialog
            _report_error(e)


def _ticked(inputs):
    """Indexes of the ticked parts."""
    out = []
    for i in range(inputs.count):
        box = adsk.core.BoolValueCommandInput.cast(inputs.item(i))
        if box and box.value:
            out.append(int(box.id[len("part"):]))
    return out


class UnlinkValidate(adsk.core.ValidateInputsEventHandler):
    def notify(self, args):
        args.areInputsValid = bool(_ticked(args.inputs))


class UnlinkExecute(adsk.core.CommandEventHandler):
    def __init__(self, links):
        super().__init__()
        self.links = links  # [(label, (BaseFeature, link dict))]

    def notify(self, args):
        try:
            for i in _ticked(args.command.commandInputs):
                label, (bf, _) = self.links[i]
                _unlink(bf)
                osc.log("unlinked %s" % label)
        except Exception as e:
            _report_error(e)


def _unlink(bf):
    """Forget the Onshape part behind a base feature; its bodies are not touched."""
    for name in (ATTR_LINK, ATTR_TOPO):
        attr = bf.attributes.itemByName(ATTR_GROUP, name)
        if attr:
            attr.deleteMe()
    prefix = "Onshape: "
    if bf.name.startswith(prefix):
        bf.name = bf.name[len(prefix):]


# ---------------------------------------------------------------------------
# add-in lifecycle: an "Onshape" panel on the Design Solid tab and on every
# Manufacture tab, with both buttons promoted (big icons).
# ---------------------------------------------------------------------------
def _resource_dir(name):
    d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "resources", name)
    return d if os.path.isdir(d) else ""


def _define(cmd_id, name, tip, handler_cls, icon=""):
    defs = _ui.commandDefinitions
    old = defs.itemById(cmd_id)
    if old:
        old.deleteMe()
    cd = defs.addButtonDefinition(cmd_id, name, tip, _resource_dir(icon) if icon else "")
    h = handler_cls()
    cd.commandCreated.add(h)
    _handlers.append(h)
    return cd


def _target_tabs():
    tabs = []
    ws = _ui.workspaces.itemById(DESIGN_WS)
    if ws:
        t = ws.toolbarTabs.itemById("SolidTab")
        if t:
            tabs.append(t)
    ws = _ui.workspaces.itemById(CAM_WS)
    if ws:
        for i in range(ws.toolbarTabs.count):
            tabs.append(ws.toolbarTabs.item(i))
    return tabs


def _panel_id(tab):
    return "%s_%s" % (PANEL_ID, tab.id)


def run(context):
    global _app, _ui
    try:
        _app = adsk.core.Application.get()
        _ui = _app.userInterface
        buttons = [
            _define(CMD_LINK, "Link Onshape Parts",
                    "Search your Onshape documents, pick parts and bring them into this design.",
                    LinkCreated, "link"),
            _define(CMD_UPDATE, "Update from Onshape",
                    "Re-fetch all linked Onshape parts and update them in place, "
                    "keeping your CAM setups.", UpdateCreated, "update"),
        ]
        unlink = _define(CMD_UNLINK, "Unlink Onshape Parts",
                         "Disconnect parts from Onshape. They stay in this design, but "
                         "Update from Onshape no longer changes them.", UnlinkCreated)
        keys = _define(CMD_KEYS, "Onshape API Keys",
                       "Enter or change the Onshape API keys this add-in uses.", KeysCreated)
        _define(CMD_DO_LINK, "Import Onshape Parts", "Imports the parts picked in the panel.",
                DoLinkCreated)
        _define(CMD_APPLY_UPDATE, "Apply Onshape Update", "Swaps in updated Onshape geometry.",
                ApplyUpdateCreated)
        for event_id, handler_cls in ((REPLY_EVENT, ReplyReady), (UPDATE_EVENT, UpdateEvent)):
            try:
                _app.unregisterCustomEvent(event_id)  # left over from a previous run
            except Exception:
                pass
            ev = _app.registerCustomEvent(event_id)
            h = handler_cls()
            ev.add(h)
            _handlers.append(h)
        for tab in _target_tabs():
            panel = tab.toolbarPanels.itemById(_panel_id(tab))
            if not panel:
                panel = tab.toolbarPanels.add(_panel_id(tab), "ONSHAPE", "", False)
            for cd in buttons:
                if not panel.controls.itemById(cd.id):
                    ctrl = panel.controls.addCommand(cd)
                    ctrl.isPromoted = True
                    ctrl.isPromotedByDefault = True
            for cd in (unlink, keys):  # in the panel's dropdown
                if not panel.controls.itemById(cd.id):
                    panel.controls.addCommand(cd)
        try:
            dev = bool(osc.read_config().get("dev_channel"))
        except Exception:
            dev = False
        devchannel.start(sys.modules[__name__], dev)
    except Exception:
        if _ui:
            _ui.messageBox("OnshapeLink failed to start:\n" + traceback.format_exc())


def stop(context):
    try:
        if _update_pd:
            _update_pd.hide()
        for tab in _target_tabs():
            panel = tab.toolbarPanels.itemById(_panel_id(tab))
            if panel:
                panel.deleteMe()
        for cid in (CMD_LINK, CMD_UPDATE, CMD_DO_LINK, CMD_APPLY_UPDATE, CMD_UNLINK,
                    CMD_KEYS):
            cd = _ui.commandDefinitions.itemById(cid)
            if cd:
                cd.deleteMe()
        pal = _ui.palettes.itemById(PALETTE_ID)
        if pal:
            pal.deleteMe()
        for event_id in (REPLY_EVENT, UPDATE_EVENT):
            _app.unregisterCustomEvent(event_id)
        _handlers.clear()
    except Exception:
        pass
    devchannel.stop()
