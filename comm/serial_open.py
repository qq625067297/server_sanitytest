# -*- coding: utf-8 -*-
"""Open a serial port without waiting forever on a wedged tty."""
from __future__ import annotations

import threading


def open_serial_timed(factory, timeout_s=10.0):
    """Call ``factory()`` and return the port. Timeout raises TimeoutError.

    If the open finishes after the deadline, the late port is closed so the
    tty is not left busy.
    """
    box = {}
    done = threading.Event()
    abandoned = threading.Event()

    def _open():
        try:
            port = factory()
        except Exception as exc:
            if not abandoned.is_set():
                box["err"] = exc
            done.set()
            return
        if abandoned.is_set():
            try:
                port.close()
            except Exception:
                pass
            return
        box["port"] = port
        done.set()
        if abandoned.is_set():
            try:
                port.close()
            except Exception:
                pass
            box.pop("port", None)

    worker = threading.Thread(target=_open, daemon=True)
    worker.start()
    if not done.wait(float(timeout_s)):
        abandoned.set()
        worker.join(1.0)
        late = box.pop("port", None)
        if late is not None:
            try:
                late.close()
            except Exception:
                pass
        raise TimeoutError("serial open timed out after %ss" % timeout_s)
    if "err" in box:
        raise box["err"]
    return box.get("port")
