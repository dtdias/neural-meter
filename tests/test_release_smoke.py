from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from scripts import release_smoke


def test_resolve_exe_requires_dist_path_and_matching_sha256(tmp_path: Path) -> None:
    exe = tmp_path / "dist" / "NeuralMeter.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"frozen build fixture")
    expected = hashlib.sha256(exe.read_bytes()).hexdigest()

    resolved, actual = release_smoke._resolve_exe(str(exe), expected.upper())

    assert resolved == exe.resolve()
    assert actual == expected


def test_resolve_exe_rejects_mismatch_and_non_dist_output(tmp_path: Path) -> None:
    exe = tmp_path / "dist" / "NeuralMeter.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"frozen build fixture")

    with pytest.raises(ValueError, match="does not match"):
        release_smoke._resolve_exe(str(exe), "0" * 64)
    outside = tmp_path / "NeuralMeter.exe"
    outside.write_bytes(b"frozen build fixture")
    with pytest.raises(ValueError, match="explicit dist folder"):
        release_smoke._resolve_exe(str(outside), "0" * 64)


def test_isolated_environment_scrubs_auth_profiles_and_qt_overrides(tmp_path: Path) -> None:
    system_root = tmp_path / "Windows"
    data_dir, profile, temp_dir = tmp_path / "data", tmp_path / "profile", tmp_path / "tmp"
    source = {
        "SystemRoot": str(system_root),
        "PATH": "C:\\Users\\person\\provider-bin",
        "HOME": "C:\\Users\\person",
        "USERPROFILE": "C:\\Users\\person",
        "LOCALAPPDATA": "C:\\Users\\person\\AppData\\Local",
        "NEURALMETER_DATA_DIR": "C:\\Users\\person\\NeuralMeter",
        "ANTHROPIC_API_KEY": "secret-api-key",
        "OPENAI_AUTH_TOKEN": "secret-token",
        "HTTPS_PROXY": "http://secret-proxy",
        "PYTHONPATH": "C:\\Users\\person\\python",
        "QT_SCALE_FACTOR": "2",
        "SAFE_SETTING": "not inherited",
    }

    env = release_smoke._isolated_environment(source, data_dir, profile, temp_dir, "offscreen")

    assert set(env) == {
        "SystemRoot",
        "WINDIR",
        "COMSPEC",
        "PATH",
        "PATHEXT",
        "NEURALMETER_DATA_DIR",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
        "QT_QPA_PLATFORM",
        "QT_QPA_FONTDIR",
        "PYTHONIOENCODING",
    }
    assert env["PATH"] == str(system_root / "System32")
    assert env["NEURALMETER_DATA_DIR"] == str(data_dir)
    assert env["HOME"] == env["USERPROFILE"] == str(profile)
    assert env["APPDATA"] == str(profile / "AppData" / "Roaming")
    assert env["LOCALAPPDATA"] == str(profile / "AppData" / "Local")
    assert env["QT_QPA_PLATFORM"] == "offscreen"
    assert env["QT_QPA_FONTDIR"] == str(system_root / "Fonts")
    assert (
        not {
            "ANTHROPIC_API_KEY",
            "OPENAI_AUTH_TOKEN",
            "HTTPS_PROXY",
            "PYTHONPATH",
            "QT_SCALE_FACTOR",
            "SAFE_SETTING",
        }
        & env.keys()
    )
    assert not any(value.startswith("C:\\Users\\person") for value in env.values())
    assert all(path.is_dir() for path in (data_dir, profile, temp_dir))


@pytest.mark.skipif(os.name != "nt", reason="frozen smoke supports Windows only")
def test_auto_qpa_uses_native_local_and_offscreen_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert release_smoke._select_qpa("auto") == "windows"

    monkeypatch.setenv("CI", "true")
    assert release_smoke._select_qpa("auto") == "offscreen"


def test_smoke_refuses_repository_evidence_path() -> None:
    with pytest.raises(ValueError, match="outside repository"):
        release_smoke.run_smoke("", "", "auto", str(release_smoke.ROOT / "dist"))


@pytest.mark.skipif(os.name != "nt", reason="frozen smoke supports Windows only")
def test_unknown_owned_child_fails_smoke_and_preserves_scratch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class FakeProcess:
        def __init__(self, pid: int, created_at: float) -> None:
            self.pid = pid
            self.created_at = created_at
            self.alive = True
            self.terminate_calls = 0
            self.kill_calls = 0

        def is_running(self) -> bool:
            if not self.alive:
                raise FakePsutil.NoSuchProcess(self.pid)
            return True

        def create_time(self) -> float:
            if not self.alive:
                raise FakePsutil.NoSuchProcess(self.pid)
            return self.created_at

        def terminate(self) -> None:
            self.terminate_calls += 1
            self.alive = False

        def kill(self) -> None:
            self.kill_calls += 1
            self.alive = False

    class FakePsutil:
        class Error(Exception):
            pass

        class NoSuchProcess(Error):
            pass

        class AccessDenied(Error):
            pass

        def __init__(self, processes: dict[int, FakeProcess]) -> None:
            self.processes = processes
            self.access_denied: set[int] = set()

        def Process(self, pid: int) -> FakeProcess:
            if pid in self.access_denied:
                raise self.AccessDenied(pid)
            try:
                process = self.processes[pid]
            except KeyError as exc:
                raise self.NoSuchProcess(pid) from exc
            if not process.alive:
                raise self.NoSuchProcess(pid)
            return process

        @staticmethod
        def wait_procs(processes: list[FakeProcess], timeout: float) -> tuple[list, list]:
            return (
                [process for process in processes if not process.alive],
                [process for process in processes if process.alive],
            )

    class FakeLauncher:
        def __init__(self, process: FakeProcess) -> None:
            self.pid = process.pid
            self.process = process
            self.returncode = 0

        def poll(self) -> int | None:
            return None if self.process.alive else self.returncode

        def wait(self, timeout: float) -> int:
            if self.poll() is None:
                raise release_smoke.subprocess.TimeoutExpired("fake-launcher", timeout)
            return self.returncode

    root, child = FakeProcess(601, 10.0), FakeProcess(602, 11.0)
    launcher = FakeLauncher(root)
    fake_psutil = FakePsutil({root.pid: root, child.pid: child})
    fake_psutil.access_denied.add(child.pid)
    monkeypatch.setattr(release_smoke, "psutil", fake_psutil)

    exe = tmp_path / "dist" / "NeuralMeter.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"frozen fixture")
    monkeypatch.setattr(
        release_smoke,
        "_resolve_exe",
        lambda *_args: (exe.resolve(), hashlib.sha256(exe.read_bytes()).hexdigest()),
    )
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))
    monkeypatch.setattr(release_smoke, "_reserve_loopback_port", lambda: 8766)
    monkeypatch.setattr(release_smoke, "_port_is_closed", lambda _port: True)

    def fake_popen(*_args, **kwargs) -> FakeLauncher:
        kwargs["stdout"].write(f"NeuralMeter {release_smoke.__version__}\n".encode("ascii"))
        kwargs["stdout"].flush()
        return launcher

    # The launcher is started through the Job Object wrapper; this fake has no job (the legacy
    # parent-link path), so these tests keep exercising the unknown-ownership handling.
    monkeypatch.setattr(release_smoke.perf_check.win_job, "spawn_in_job", fake_popen)

    def fake_ready(
        _launcher, ready_file: Path, nonce: str, _psutil, records: dict, **_kwargs
    ) -> int:
        records[root.pid] = (root.created_at, root)
        records[child.pid] = (child.created_at, child)
        ready_file.parent.mkdir(parents=True, exist_ok=True)
        ready_file.write_text(
            json.dumps(
                {
                    "nonce": nonce,
                    "pid": child.pid,
                    "dashboard_url": "http://127.0.0.1:8766/",
                }
            ),
            encoding="utf-8",
        )
        return child.pid

    monkeypatch.setattr(release_smoke.perf_check, "_wait_for_ready_pid", fake_ready)

    def fake_request(_port, method: str, path: str, *_args, **_kwargs):
        if method == "POST":
            root.alive = False
            return 200, {}, b'{"ok":true}'
        if path == "/":
            return 200, {}, b"Seu trabalho"
        if path == "/assets/icons/mark.svg":
            return 200, {}, b"<svg></svg>"
        if path == "/api/snapshot":
            return 200, {}, b'{"sources":{"claude":{"consent":false}}}'
        if path == "/api/bootstrap":
            return 200, {"Set-Cookie": "nm_session=csrf;"}, b'{"csrf":"csrf"}'
        raise AssertionError(f"unexpected smoke request: {method} {path}")

    monkeypatch.setattr(release_smoke, "_request", fake_request)
    removed: list[Path] = []
    monkeypatch.setattr(release_smoke.shutil, "rmtree", lambda path: removed.append(Path(path)))

    evidence_dir = tmp_path / "smoke-evidence"
    exit_code = release_smoke.main(
        [
            "--exe",
            str(exe),
            "--expected-sha256",
            "a" * 64,
            "--qpa",
            "offscreen",
            "--evidence-dir",
            str(evidence_dir),
        ]
    )

    report = json.loads((evidence_dir / "release-smoke.json").read_text(encoding="utf-8"))
    scratch = Path(report["scratch_preserved_for_possible_orphan"])
    assert exit_code != 0
    assert report["status"] == "failed"
    assert report["ownership_status"] == "unknown"
    assert report["owned_tree_stopped"] is False
    assert report["possible_orphan"] is True
    assert report["port_closed"] is True
    assert scratch.is_dir()
    assert removed == []
    assert root.terminate_calls == root.kill_calls == 0
    assert child.terminate_calls == child.kill_calls == 0
