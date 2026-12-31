# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Neel
"""Test your Onshape API keys and export outside Fusion.

  python3 tools/check_onshape.py --docs                   # list your documents, newest first
  python3 tools/check_onshape.py <onshape-url>            # list Part Studios and parts
  python3 tools/check_onshape.py <onshape-url> --export   # also export the first part (ACIS)
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "OnshapeLink"))
import onshape_client as osc  # noqa: E402


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    if sys.argv[1] == "--docs":
        docs = osc.OnshapeClient.from_config().documents()
        for d in docs:
            print("%s  %-50s %s" % (d["modifiedAt"][:10], d["name"][:50], d["owner"]))
        print("%d document(s)" % len(docs))
        return 0
    u = osc.parse_document_url(sys.argv[1])
    c = osc.OnshapeClient.from_config(u["host"])
    studios = c.list_all(u["did"], u["wvm"], u["wvmid"])
    first = None
    for s in studios:
        print("Part Studio: %s  (%s)" % (s["name"], s["id"]))
        for p in s["parts"]:
            print("    %-40s %-6s %s" % (p["name"], p["bodyType"], p["partId"]))
            first = first or {"eid": s["id"], "partId": p["partId"], "name": p["name"]}
    if "--export" in sys.argv and first:
        out = tempfile.mkdtemp(prefix="onshapelink_check_")
        paths = c.export_parts(u["did"], u["wvm"], u["wvmid"], [first], out)
        for path in paths.values():
            print("\nExported %s -> %s (%d bytes, %g mm per unit)"
                  % (first["name"], path, os.path.getsize(path), osc.sat_mm_per_unit(path)))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except osc.OnshapeError as e:
        print("Error:", e)
        sys.exit(1)
