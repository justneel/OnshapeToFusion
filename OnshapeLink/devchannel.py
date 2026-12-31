# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Neel
"""Development control channel: drive the add-in from outside Fusion.

Off unless ~/.onshape_fusion/config.json has "dev_channel": true.

A background thread watches ~/.onshape_fusion/dev/cmd.json. Each command is
run on Fusion's main thread (through a custom event) and its result written
to ~/.onshape_fusion/dev/result.json:
  {"id": ..., "cmd": "reload"}           stop, reload and restart the add-in
  {"id": ..., "cmd": "update"}           run Update from Onshape; the summary
                                         goes to the result, not a message box
  {"id": ..., "cmd": "exec", "code": s}  run Python in the add-in's module;
                                         the value of `result` is returned
tools/fusion_dev.py sends commands and waits for results.

This module is never reloaded by the add-in, so it survives "reload".
"""

import io
import json
import os
import sys
import threading
import time
import traceback
import contextlib
import importlib

import adsk.core

DEV_DIR = os.path.join(os.path.expanduser("~"), ".onshape_fusion", "dev")
CMD_PATH = os.path.join(DEV_DIR, "cmd.json")
RESULT_PATH = os.path.join(DEV_DIR, "result.json")
EVENT_ID = "OnshapeLink_Dev"

quiet = False  # True while a dev "update" runs: no message boxes
pending_id = None  # id of the dev command waiting for the update to finish

_main = None  # the add-in's main module (current version)
_event = None
_handler = None
_stop = None
_reloading = False


def _write_result(data):
    os.makedirs(DEV_DIR, exist_ok=True)
    tmp = RESULT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, default=repr)
    os.replace(tmp, RESULT_PATH)


def finish(**data):
    """Report the end of a command that completes later (update)."""
    global quiet, pending_id
    if pending_id is None:
        return False
    data["id"] = pending_id
    quiet, pending_id = False, None
    _write_result(data)
    return True


class _Handler(adsk.core.CustomEventHandler):
    def notify(self, args):
        global quiet, pending_id, _reloading, _main
        msg = json.loads(args.additionalInfo)
        cid, cmd = msg.get("id"), msg.get("cmd")
        t0 = time.time()
        try:
            if cmd == "reload":
                _reloading = True
                try:
                    _main.stop(None)
                    # Fusion loads the add-in under a name importlib can't find
                    # again, so re-run its file in the same module instead (it
                    # reloads its own submodules).
                    path = _main.__file__
                    with open(path, encoding="utf-8") as f:
                        exec(compile(f.read(), path, "exec"), vars(_main))
                    _main.run(None)
                finally:
                    _reloading = False
                _write_result({"id": cid, "ok": True, "took": time.time() - t0})
            elif cmd == "update":
                quiet, pending_id = True, cid
                _main._ui.commandDefinitions.itemById(_main.CMD_UPDATE).execute()
            elif cmd == "exec":
                env = vars(_main)
                env.pop("result", None)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    exec(msg["code"], env)
                _write_result({"id": cid, "ok": True, "result": env.get("result"),
                               "stdout": out.getvalue(), "took": time.time() - t0})
            else:
                _write_result({"id": cid, "ok": False, "error": "unknown command %r" % cmd})
        except Exception:
            quiet, pending_id = False, None
            _write_result({"id": cid, "ok": False, "error": traceback.format_exc()})


def _watch(stop):
    while not stop.is_set():
        try:
            if os.path.exists(CMD_PATH):
                with open(CMD_PATH, encoding="utf-8") as f:
                    text = f.read()
                os.remove(CMD_PATH)
                adsk.core.Application.get().fireCustomEvent(EVENT_ID, text)
        except Exception:
            pass
        stop.wait(0.3)


def start(main_module, enabled):
    """Called from the add-in's run(). Idempotent across reloads."""
    global _main, _event, _handler, _stop
    _main = main_module
    if not enabled or _stop is not None:
        return
    app = adsk.core.Application.get()
    try:
        app.unregisterCustomEvent(EVENT_ID)
    except Exception:
        pass
    _event = app.registerCustomEvent(EVENT_ID)
    _handler = _Handler()
    _event.add(_handler)
    _stop = threading.Event()
    threading.Thread(target=_watch, args=(_stop,), daemon=True).start()


def stop():
    """Called from the add-in's stop(); a dev reload keeps the channel."""
    global _event, _handler, _stop
    if _reloading or _stop is None:
        return
    _stop.set()
    try:
        _event.remove(_handler)
        adsk.core.Application.get().unregisterCustomEvent(EVENT_ID)
    except Exception:
        pass
    _event = _handler = _stop = None
