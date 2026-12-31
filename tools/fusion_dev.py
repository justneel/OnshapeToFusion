# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Neel
"""Drive the OnshapeLink add-in in a running Fusion (dev channel must be on).

  python3 tools/fusion_dev.py reload
  python3 tools/fusion_dev.py update
  python3 tools/fusion_dev.py exec 'result = _design().rootComponent.name'  # runs in the add-in module

Needs "dev_channel": true in ~/.onshape_fusion/config.json and the add-in
started once after that. See OnshapeLink/devchannel.py.
"""
import json
import os
import sys
import time
import uuid

DEV_DIR = os.path.join(os.path.expanduser("~"), ".onshape_fusion", "dev")
CMD_PATH = os.path.join(DEV_DIR, "cmd.json")
RESULT_PATH = os.path.join(DEV_DIR, "result.json")


# Stop the add-in, re-run its file in the same module (Fusion's module name
# can't be found by importlib.reload), and start it again.
RELOAD = """
devchannel._reloading = True
try:
    stop(None)
    exec(compile(open(__file__, encoding='utf-8').read(), __file__, 'exec'), globals())
    run(None)
finally:
    devchannel._reloading = False
result = 'reloaded'
"""


def send(cmd, timeout=300, **kw):
    os.makedirs(DEV_DIR, exist_ok=True)
    cid = uuid.uuid4().hex[:8]
    tmp = CMD_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dict(kw, id=cid, cmd=cmd), f)
    os.replace(tmp, CMD_PATH)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with open(RESULT_PATH, encoding="utf-8") as f:
                r = json.load(f)
            if r.get("id") == cid:
                return r
        except (OSError, ValueError):
            pass
        time.sleep(0.3)
    picked = not os.path.exists(CMD_PATH)
    raise SystemExit("no result after %ds (%s)" % (
        timeout, "command was picked up" if picked else "command not picked up: is the channel on?"))


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    cmd = sys.argv[1]
    if cmd == "exec" and len(sys.argv) < 3:
        print(__doc__)
        return 2
    kw = {"code": sys.argv[2]} if cmd == "exec" else {}
    if cmd == "reload":  # via exec, so it also works with an older devchannel in memory
        cmd, kw = "exec", {"code": RELOAD}
    r = send(cmd, **kw)
    print(json.dumps(r, indent=1))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
