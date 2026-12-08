"""Local startup diagnostics for the windowed executable.

The packaged app has no console, so an exception before the Qt event loop exits silently. This
module records the last startup phase and a sanitized traceback in
``<data dir>/startup-error.log``. Nothing is sent anywhere, and no settings, tokens, prompts or
transcript content are read or written.

Lifecycle (no file is left behind by a normal start):

- ``install`` moves a previous log that has content to ``startup-error.prev.log`` (replacing an
  older ``.prev``) and removes an empty one, so a past failure is never truncated by a later start.
- While running, native faults go to the log through ``faulthandler``.
- ``shutdown`` (registered with ``atexit``) disables ``faulthandler``, closes the stream and removes
  the log only if it is empty. A Python failure leaves its traceback in place.
"""

from __future__ import annotations

import atexit
import faulthandler
import getpass
import os
import sys
import time
import traceback
from pathlib import Path

LOG_NAME = "startup-error.log"
PREV_NAME = "startup-error.prev.log"
MAX_LOG_BYTES = 64 * 1024
MAX_MESSAGE_CHARS = 2000
HEAD_CHARS = 500
TAIL_CHARS = 1500

_phase = ["process_start"]
_fault_stream = [None]
_installed_path: list[Path | None] = [None]


def set_phase(name: str) -> None:
    """Remember the startup step that is running; reported if startup fails."""
    _phase[0] = name


def current_phase() -> str:
    return _phase[0]


def sanitize(text: str) -> str:
    """Replace the user's home and profile paths and account name before anything is written."""
    home = os.path.expanduser("~")
    for needle, marker in (
        (home, "%USERPROFILE%"),
        (os.environ.get("LOCALAPPDATA", ""), "%LOCALAPPDATA%"),
    ):
        if needle and len(needle) > 3:
            text = text.replace(needle, marker)
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    if user and len(user) > 2:
        text = text.replace(user, "<user>")
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    # Keep the start (where the traceback begins) and the end (where the exception line is).
    omitted = len(text) - HEAD_CHARS - TAIL_CHARS
    return f"{text[:HEAD_CHARS]}\n... [{omitted} caracteres omitidos] ...\n{text[-TAIL_CHARS:]}"


def log_path(data_dir: Path) -> Path:
    return Path(data_dir) / LOG_NAME


def prev_path(data_dir: Path) -> Path:
    return Path(data_dir) / PREV_NAME


def _append(path: Path, text: str) -> None:
    try:
        if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
            path.write_text("", encoding="utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(text)
    except OSError:
        pass


def record_failure(data_dir: Path, exc: BaseException) -> Path | None:
    """Append one sanitized failure record; returns the log path or None if unwritable."""
    path = log_path(data_dir)
    lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
    body = sanitize("".join(lines))
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    record = f"[{stamp}Z] phase={current_phase()} exc={type(exc).__name__}\n{body}\n"
    _append(path, record)
    return path


def _rotate_previous(data_dir: Path) -> None:
    """Keep a previous failure: move it to ``.prev``; drop an empty leftover."""
    path = log_path(data_dir)
    try:
        if not path.is_file():
            return
        if path.stat().st_size > 0:
            os.replace(path, prev_path(data_dir))
        else:
            path.unlink()
    except OSError:
        pass


def shutdown() -> None:
    """Release the native-fault stream; remove the log if nothing was written to it."""
    try:
        faulthandler.disable()
    except (RuntimeError, ValueError):
        pass
    stream = _fault_stream[0]
    _fault_stream[0] = None
    if stream is not None:
        try:
            stream.close()
        except OSError:
            pass
    path = _installed_path[0]
    if path is None:
        return
    try:
        if path.is_file() and path.stat().st_size == 0:
            path.unlink()
    except OSError:
        pass


def install(data_dir: Path) -> None:
    """Route unhandled exceptions (including Qt slots) and native faults to the local log."""
    data_dir = Path(data_dir)
    path = log_path(data_dir)
    _rotate_previous(data_dir)

    def excepthook(exc_type, exc, tb):
        record_failure(data_dir, exc)

    sys.excepthook = excepthook
    if _installed_path[0] is None:
        atexit.register(shutdown)
    _installed_path[0] = path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stream = path.open("a", encoding="utf-8")
        previous = _fault_stream[0]
        _fault_stream[0] = stream
        # Native faults written here bypass sanitize(): this output stays local (never sent
        # anywhere) and may contain raw frames and addresses. Python errors go through sanitize.
        faulthandler.enable(file=stream, all_threads=True)
        if previous is not None:
            previous.close()
    except OSError:
        pass
