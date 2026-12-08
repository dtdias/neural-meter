import os
import re
import subprocess

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if os.name == "nt":
    os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")

import pytest  # noqa: E402


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def block_real_provider_cli_processes(monkeypatch):
    real_popen = subprocess.Popen
    blocked = []

    def guarded_popen(args, *positional, **kwargs):
        if isinstance(args, str):
            first = args.strip().split(maxsplit=1)[0].strip('"') if args.strip() else ""
            candidate = os.path.basename(first).casefold()
            shell_command = kwargs.get("shell") is True
            textual_match = shell_command and re.search(
                r"(?i)(?:^|[\\/\s])(?:agy|claude|codex)(?:\.exe)?(?:$|[\s])", args
            )
        else:
            first = args[0] if args else ""
            candidate = os.path.basename(os.fspath(first)).casefold()
            textual_match = False
        provider = candidate in {
            "agy",
            "agy.exe",
            "claude",
            "claude.exe",
            "codex",
            "codex.exe",
        }
        if provider or textual_match:
            blocked.append(candidate if provider else "shell-command")
            raise AssertionError("real provider CLI process blocked in tests")
        return real_popen(args, *positional, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
    yield
    assert blocked == [], f"real provider CLI spawn attempts blocked: {blocked}"


@pytest.fixture
def tmp_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALMETER_DATA_DIR", str(tmp_path))
    return tmp_path
