"""Minimal Onshape REST client used by the OnshapeLink Fusion add-in.

Pure standard library so it runs inside Fusion's bundled Python and from a
normal terminal (see tools/check_onshape.py).
"""

import base64
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

API_VERSION = "v6"
CONFIG_DIR = os.path.join(os.path.expanduser("~"), ".onshape_fusion")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
LOG_PATH = os.path.join(CONFIG_DIR, "onshapelink.log")


def log(msg):
    """Append a timestamped line to the log (kept under ~1 MB)."""
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 1_000_000:
            os.replace(LOG_PATH, LOG_PATH + ".old")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass

_URL_RE = re.compile(
    r"https?://(?P<host>[^/]+)/documents/(?P<did>[0-9a-f]{24})/"
    r"(?P<wvm>[wvm])/(?P<wvmid>[0-9a-f]{24})(?:/e/(?P<eid>[0-9a-f]{24}))?"
)


class OnshapeError(Exception):
    pass


def sat_mm_per_unit(path):
    """Millimetres per model unit from an ACIS .sat header (1.0 if unreadable).

    The header's third record is "<mm per unit> <resabs> <resnor>"; it ends
    before the first entity record ("-0 body ..." or "body ...").
    """
    tokens = []
    with open(path, encoding="latin-1") as f:
        for i, line in enumerate(f):
            if i > 0 and re.match(r"\s*(-?\d+\s+)?body\b", line):
                break
            tokens += line.split()
            if i > 10:
                break
    try:
        mm = float(tokens[-3])
        float(tokens[-2]), float(tokens[-1])
    except (IndexError, ValueError):
        return 1.0
    return mm if 1e-6 < mm < 1e6 else 1.0


def parse_document_url(url):
    """Return dict(host, did, wvm, wvmid, eid) from an Onshape URL."""
    m = _URL_RE.search(url.strip())
    if not m:
        raise OnshapeError("Not an Onshape document URL:\n" + url)
    return m.groupdict()


KEYS_HINT = "Add them with ONSHAPE > Onshape API Keys in the toolbar."


class MissingKeys(OnshapeError):
    pass


def _private(path):
    """Make the file readable by this user only (no-op where unsupported)."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def read_config():
    """The config dict ({} if there is no file yet). Does not require keys."""
    if not os.path.exists(CONFIG_PATH):
        return {}
    _private(CONFIG_PATH)  # older versions wrote it world-readable
    with open(CONFIG_PATH, encoding="utf-8") as f:
        text = f.read()
    # TextEdit and friends turn " into curly quotes; accept those.
    for bad in ("“", "”", "„", "‟"):
        text = text.replace(bad, '"')
    try:
        cfg = json.loads(text)
    except ValueError as e:
        raise OnshapeError("%s is not valid JSON (%s).\n%s" % (CONFIG_PATH, e, KEYS_HINT))
    return cfg if isinstance(cfg, dict) else {}


def load_config():
    """The config dict; raises MissingKeys if the API keys are not set."""
    cfg = read_config()
    if not cfg.get("access_key") or not cfg.get("secret_key"):
        raise MissingKeys("No Onshape API keys set.\n" + KEYS_HINT)
    return cfg


def save_keys(access_key, secret_key):
    """Store the API keys, keeping any other settings in the file."""
    try:
        cfg = read_config()
    except OnshapeError:
        cfg = {}  # unreadable file: replace it
    cfg["access_key"], cfg["secret_key"] = access_key.strip(), secret_key.strip()
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    _private(tmp)
    os.replace(tmp, CONFIG_PATH)


def _ssl_context():
    ctx = ssl.create_default_context()
    try:  # Fusion's Python sometimes lacks system certs; certifi fixes that.
        import certifi  # type: ignore

        ctx.load_verify_locations(certifi.where())
    except Exception:
        pass
    return ctx


class OnshapeClient:
    def __init__(self, access_key, secret_key, host="cad.onshape.com"):
        token = base64.b64encode(("%s:%s" % (access_key, secret_key)).encode()).decode()
        self._auth = "Basic " + token
        self.base = "https://" + host
        self._ctx = _ssl_context()

    @classmethod
    def from_config(cls, host="cad.onshape.com"):
        cfg = load_config()
        return cls(cfg["access_key"], cfg["secret_key"], cfg.get("host", host))

    # ---- low level -------------------------------------------------------
    def _request(self, method, path, query=None, body=None, raw=False, timeout=120):
        url = self.base + "/api/%s%s" % (API_VERSION, path)
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", self._auth)
        req.add_header("Accept", "application/octet-stream" if raw else "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, context=self._ctx, timeout=timeout) as resp:
                payload = resp.read()
            log("%s %s -> %d, %d bytes, %.2fs" % (method, path, resp.status, len(payload),
                                                   time.time() - t0))
        except urllib.error.HTTPError as e:
            log("%s %s -> HTTP %d, %.2fs" % (method, path, e.code, time.time() - t0))
            detail = e.read().decode(errors="replace")[:500]
            if e.code in (401, 403):
                raise OnshapeError(
                    "Onshape refused access (%d). Check your API keys (ONSHAPE > "
                    "Onshape API Keys) and that they can read this document.\n%s"
                    % (e.code, detail)
                )
            raise OnshapeError("Onshape %s %s failed (%d): %s" % (method, path, e.code, detail))
        except urllib.error.URLError as e:
            log("%s %s -> %s, %.2fs" % (method, path, e.reason, time.time() - t0))
            raise OnshapeError("Could not reach Onshape: %s" % e.reason)
        return payload if raw else json.loads(payload or b"null")

    def whoami(self, timeout=20):
        """Name of the Onshape user these keys belong to (checks the keys)."""
        # Bad keys get an empty 200 here rather than a 401.
        r = self._request("GET", "/users/sessioninfo", timeout=timeout)
        if not isinstance(r, dict) or not r.get("id"):
            raise OnshapeError("Onshape did not accept these API keys.")
        return r.get("name") or r.get("email") or r["id"]

    # ---- documents / parts ----------------------------------------------
    def documents(self, max_docs=500, newer_than=None):
        """Your documents, most recently modified first.

        newer_than: ISO date string; stop once documents get older than it.
        [{id, name, modifiedAt, workspace, owner}]
        """
        out, offset = [], 0
        while len(out) < max_docs:
            r = self._request("GET", "/documents", {
                "sortColumn": "modifiedAt", "sortOrder": "desc",
                "offset": offset, "limit": 20,
            })
            items = r.get("items") or []
            for d in items:
                ws = (d.get("defaultWorkspace") or {}).get("id")
                if not ws:
                    continue
                out.append({
                    "id": d["id"], "name": d.get("name") or d["id"],
                    "modifiedAt": d.get("modifiedAt") or "",
                    "workspace": ws,
                    "owner": (d.get("owner") or {}).get("name", ""),
                })
            if not items or not r.get("next"):
                break
            if newer_than and out and out[-1]["modifiedAt"] < newer_than:
                break
            offset += len(items)
        return out

    def part_studios(self, did, wvm, wvmid):
        """[{id, name}] for every Part Studio tab in the document."""
        els = self._request(
            "GET", "/documents/d/%s/%s/%s/elements" % (did, wvm, wvmid),
            {"elementType": "PARTSTUDIO"},
        )
        return [{"id": e["id"], "name": e["name"]} for e in els]

    def all_parts(self, did, wvm, wvmid):
        """{(eid, partId): {partId, name, bodyType}} for every usable part in the document.

        One request for the whole document. Skips meshes, wires, composite
        parts and sheet-metal flat patterns, none of which are useful for CAM.
        """
        ps = self._request("GET", "/parts/d/%s/%s/%s" % (did, wvm, wvmid),
                           {"withThumbnails": "false"})
        return self._usable_parts(ps)

    def studio_parts(self, did, wvm, wvmid, eid):
        """Like all_parts, for one Part Studio. A deleted Part Studio gives {}."""
        try:
            ps = self._request("GET", "/parts/d/%s/%s/%s/e/%s" % (did, wvm, wvmid, eid),
                               {"withThumbnails": "false"})
        except OnshapeError as e:
            if "(404)" in str(e) or "Invalid element id" in str(e):
                return {}  # the Part Studio was deleted
            raise
        return self._usable_parts(ps, eid)

    def body_details(self, did, wvm, wvmid, eid, part_id):
        """Onshape's topology for one part, with its stable entity IDs.

        Returns {"mv": microversion, "faces": [...], "edges": [...], "vertices": [...]}
        with lengths in cm and areas in cm^2 (Fusion's units):
          face:   {"id", "type", "area", "lo", "hi" (box), "edges": [edge ids]}
          edge:   {"id", "type", "len", "s", "m", "e"}  (start, mid, end points)
                  lines also "o", "d" (origin, direction); circles "o", "n", "r"
                  (origin, normal, radius)
          vertex: {"id", "p"}
        """
        r = self._request("GET", "/parts/d/%s/%s/%s/e/%s/partid/%s/bodydetails"
                          % (did, wvm, wvmid, eid, urllib.parse.quote(part_id, safe="")))

        def pt(v):
            return [round(100.0 * v[k], 7) for k in ("x", "y", "z")]  # m -> cm

        def vec(v):
            return [v[k] for k in ("x", "y", "z")]

        out = {"mv": (r.get("microversionId") or {}).get("theId"),
               "faces": [], "edges": [], "vertices": []}
        for b in r.get("bodies") or []:
            for f in b.get("faces") or []:
                edges = [c["edgeId"] for lp in f.get("loops") or [] for c in lp.get("coedges") or []]
                box = f.get("box") or {}
                out["faces"].append({"id": f["id"], "type": (f.get("surface") or {}).get("type"),
                                     "area": f.get("area", 0.0) * 1e4, "edges": edges,
                                     "lo": pt(box["minCorner"]) if box else None,
                                     "hi": pt(box["maxCorner"]) if box else None})
            for e in b.get("edges") or []:
                g = e.get("geometry") or {}
                if "startPoint" not in g:
                    continue
                c = e.get("curve") or {}
                d = {"id": e["id"], "type": c.get("type"), "len": g.get("length", 0.0) * 100.0,
                     "s": pt(g["startPoint"]), "m": pt(g["midPoint"]), "e": pt(g["endPoint"])}
                if c.get("type") == "LINE":
                    d.update(o=pt(c["origin"]), d=vec(c["direction"]))
                elif c.get("type") == "CIRCLE":
                    d.update(o=pt(c["origin"]), n=vec(c["normal"]), r=100.0 * c["radius"])
                out["edges"].append(d)
            for v in b.get("vertices") or []:
                out["vertices"].append({"id": v["id"], "p": pt(v["point"])})
        return out

    def translate_ids(self, did, wvm, wvmid, eid, source_mv, ids):
        """{old id: [current ids]} for part, face, edge and vertex IDs.

        IDs are only stable while the features before them stay the same:
        deleting a feature can renumber every part after it, and an old ID can
        then belong to a different part. source_mv is the document microversion
        the IDs were read at. An ID that no longer resolves gives [].
        """
        r = self._request("POST", "/partstudios/d/%s/%s/%s/e/%s/idtranslations"
                          % (did, wvm, wvmid, eid),
                          body={"sourceDocumentMicroversion": source_mv, "ids": sorted(set(ids))})
        return {i["source"]: (i.get("target") or []) if i.get("status") == "OK" else []
                for i in r["ids"]}

    def _usable_parts(self, ps, eid=None):
        out = {}
        for p in ps:
            body_type = (p.get("bodyType") or "solid").lower()
            if body_type not in ("solid", "sheet") or p.get("isMesh") or p.get("isFlattenedBody"):
                continue
            out[(p.get("elementId") or eid, p["partId"])] = {
                "partId": p["partId"], "name": p.get("name") or p["partId"],
                "bodyType": body_type}
        return out

    def list_all(self, did, wvm, wvmid):
        """[{id, name, parts:[...]}] for every Part Studio, in tab order."""
        parts = self.all_parts(did, wvm, wvmid)
        result = []
        for ps in self.part_studios(did, wvm, wvmid):
            ps["parts"] = [p for (eid, _), p in parts.items() if eid == ps["id"]]
            result.append(ps)
        return result

    # ---- export -----------------------------------------------------------
    def start_export(self, did, wvm, wvmid, eid, part_id, fmt="ACIS"):
        body = {
            "formatName": fmt,
            "partIds": part_id,
            "storeInDocument": False,
            "flattenAssemblies": False,
            "yAxisIsUp": False,
        }
        t = self._request(
            "POST", "/partstudios/d/%s/%s/%s/e/%s/translations" % (did, wvm, wvmid, eid),
            body=body,
        )
        return t["id"]

    def wait_translation(self, tid, timeout=300, poll=1.0, on_wait=None):
        """Wait for a translation and return its externalData id."""
        deadline = time.time() + timeout
        while True:
            t = self._request("GET", "/translations/%s" % tid)
            state = t.get("requestState")
            if state == "DONE":
                ids = t.get("resultExternalDataIds") or []
                if not ids:
                    raise OnshapeError("Translation finished but returned no file.")
                return ids[0]
            if state == "FAILED":
                raise OnshapeError("Onshape export failed: %s" % t.get("failureReason"))
            if time.time() > deadline:
                raise OnshapeError("Timed out waiting for Onshape export.")
            if on_wait:
                on_wait()
            time.sleep(poll)

    def download_external(self, did, fid, dest_path):
        data = self._request("GET", "/documents/d/%s/externaldata/%s" % (did, fid), raw=True)
        with open(dest_path, "wb") as f:
            f.write(data)
        return dest_path

    def export_parts(self, did, wvm, wvmid, items, dest_dir, on_wait=None, fmt="ACIS"):
        """Export each item ({eid, partId}) to its own file (ACIS .sat by default).

        Fusion can read ACIS straight into temporary bodies, which STEP cannot.
        All translations are started first and then awaited, so several
        parts export in parallel on Onshape's side. Returns {(eid, partId): path}.
        """
        ext = {"ACIS": ".sat", "STEP": ".step"}.get(fmt, "." + fmt.lower())
        os.makedirs(dest_dir, exist_ok=True)
        started = {}
        for it in items:
            started[(it["eid"], it["partId"])] = self.start_export(
                did, wvm, wvmid, it["eid"], it["partId"], fmt)
        paths = {}
        for i, (key, tid) in enumerate(started.items()):
            fid = self.wait_translation(tid, on_wait=on_wait)
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", "%s_%s" % key)
            paths[key] = self.download_external(
                did, fid, os.path.join(dest_dir, "%d_%s%s" % (i, safe, ext)))
        return paths

    def export_with_ids(self, did, wvm, wvmid, items, dest_dir, on_wait=None):
        """export_parts() plus body_details() for each item.

        The export can't be pinned to a microversion, so read the microversion
        before and after: if they differ, Onshape changed during the export and
        the IDs may not match the exported geometry (logged, not fatal).
        Returns (paths, {(eid, partId): details}).
        """
        first = items[0]
        mv0 = self.body_details(did, wvm, wvmid, first["eid"], first["partId"])["mv"]
        paths = self.export_parts(did, wvm, wvmid, items, dest_dir, on_wait)
        details = {}
        for it in items:
            key = (it["eid"], it["partId"])
            details[key] = self.body_details(did, wvm, wvmid, it["eid"], it["partId"])
            d = details[key]
            log("osid: %s has %d faces, %d edges, %d vertices (microversion %s)"
                % (it.get("name", key), len(d["faces"]), len(d["edges"]), len(d["vertices"]),
                   d["mv"]))
            if d["mv"] != mv0:
                log("osid: WARNING Onshape changed during the export (%s -> %s); "
                    "IDs may not match the geometry" % (mv0, d["mv"]))
        return paths, details
