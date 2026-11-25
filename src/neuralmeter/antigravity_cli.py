"""Read-only discovery for standalone Antigravity CLI (quota protocol unavailable)."""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

_VERSION_RE = re.compile(
    r"^(?:agy(?:\s+CLI)?\s+)?v?(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?)$",
    re.IGNORECASE,
)
_MAX_VERSION_OUTPUT = 1024


@dataclass(frozen=True)
class AntigravityCliDiscovery:
    executable: Path | None
    version: str | None


def _explicit_path_executable() -> Path | None:
    """Resolve official per-user path or absolute PATH; never cwd or shell shims."""
    local = os.environ.get("LOCALAPPDATA")
    candidates = (
        [Path(local) / "agy" / "bin" / "agy.exe"] if local and Path(local).is_absolute() else []
    )
    candidates.extend(
        Path(entry.strip().strip('"')) / "agy.exe"
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry.strip().strip('"') and Path(entry.strip().strip('"')).is_absolute()
    )
    for candidate in candidates:
        try:
            candidate = candidate.resolve(strict=True)
            if candidate.is_file() and candidate.suffix.casefold() == ".exe":
                return candidate
        except OSError:
            continue
    return None


def _version(executable: Path) -> str | None:
    """Run only documented, non-interactive --version; discard all unrecognized output."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key.casefold() in {"path", "systemroot", "windir", "temp", "tmp"}
    }
    try:
        process = subprocess.Popen(
            [str(executable), "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=Path.home(),
            env=env,
            shell=False,
            bufsize=0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return None

    output = bytearray()
    deadline = time.monotonic() + 3.0
    try:
        if process.stdout is None:
            return None
        fd = process.stdout.fileno()
        # Windows supports non-blocking anonymous pipes in supported Python versions.
        # If platform/runtime lacks this, fail closed rather than create a reader thread.
        os.set_blocking(fd, False)
        while True:
            try:
                chunk = os.read(fd, _MAX_VERSION_OUTPUT + 1 - len(output))
            except BlockingIOError:
                chunk = None
            if chunk == b"":
                break
            if chunk:
                output.extend(chunk)
                if len(output) > _MAX_VERSION_OUTPUT:
                    _stop_probe_child(process)
                    return None
            elif process.poll() is not None:
                # Inherited writers can still append output; stop bounded and fail closed.
                if chunk is None:
                    return None
                break
            if time.monotonic() >= deadline:
                _stop_probe_child(process)
                return None
            if chunk is None:
                time.sleep(0.01)
        if process.poll() is None:
            process.wait(timeout=max(0.001, deadline - time.monotonic()))
    except (AttributeError, OSError, ValueError, NotImplementedError, subprocess.TimeoutExpired):
        _stop_probe_child(process)
        return None
    finally:
        if process.poll() is None:
            _stop_probe_child(process)
        try:
            process.stdout.close()
        except (OSError, ValueError):
            pass
    if process.returncode != 0:
        return None
    text = bytes(output).decode("utf-8", errors="replace").strip()
    match = _VERSION_RE.search(text)
    return match.group(1) if match else None


def _stop_probe_child(process) -> None:
    """Stop only exact subprocess created above; never inspect or signal other PIDs."""
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        return
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            return
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            return


def discover_antigravity_cli() -> AntigravityCliDiscovery:
    executable = _explicit_path_executable()
    return AntigravityCliDiscovery(executable, _version(executable) if executable else None)
