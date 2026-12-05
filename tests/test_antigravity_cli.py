import os
import subprocess
import sys
import time
from pathlib import Path

from neuralmeter.antigravity_cli import (
    _MAX_VERSION_OUTPUT,
    _version,
    discover_antigravity_cli,
)

_REAL_POPEN = subprocess.Popen


class _FdStream:
    def __init__(self, fd):
        self.fd = fd

    def fileno(self):
        return self.fd

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class _PipeProcess:
    def __init__(self, payload=b"agy 1.5.9\n", *, timeout=False, exited=True):
        read_fd, write_fd = os.pipe()
        if payload:
            os.write(write_fd, payload)
        os.close(write_fd)
        self.stdout = _FdStream(read_fd)
        self.returncode = 0 if exited else None
        self.timeout = timeout
        self.wait_calls = 0
        self.terminate_calls = 0
        self.kill_calls = 0

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self.timeout and self.wait_calls == 1:
            raise subprocess.TimeoutExpired("agy --version", timeout)
        self.returncode = self.returncode if self.returncode is not None else 0
        return self.returncode

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminate_calls += 1
        self.returncode = 1

    def kill(self):
        self.kill_calls += 1
        self.returncode = -9


def _patch_process(monkeypatch, proc, calls=None):
    def popen(argv, **kwargs):
        if calls is not None:
            calls.append((argv, kwargs))
        return proc

    monkeypatch.setattr("neuralmeter.antigravity_cli.subprocess.Popen", popen)


def test_discovers_absolute_path_and_runs_version_with_safe_arguments(monkeypatch, tmp_path):
    executable = tmp_path / "agy.exe"
    executable.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "isolated-local"))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AGY_PRIVATE_SENTINEL", "must-not-be-inherited")
    process, calls = _PipeProcess(), []
    _patch_process(monkeypatch, process, calls)

    result = discover_antigravity_cli()

    assert result.executable == executable.resolve()
    assert result.version == "1.5.9"
    argv, kwargs = calls[0]
    assert argv == [str(executable.resolve()), "--version"]
    assert kwargs["shell"] is False
    assert kwargs["cwd"] == Path.home()
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert "AGY_PRIVATE_SENTINEL" not in kwargs["env"]
    assert "private" not in repr(result)


def test_ignores_relative_path_poison_and_shell_shims(monkeypatch, tmp_path):
    executable = tmp_path / "agy.exe"
    executable.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "isolated-local"))
    (tmp_path / "agy.cmd").touch()
    monkeypatch.setenv("PATH", f".{os.pathsep}{tmp_path}")
    _patch_process(monkeypatch, _PipeProcess(b"1.5.9"))
    result = discover_antigravity_cli()
    assert result.executable == executable.resolve()


def test_unknown_version_output_stays_unknown(monkeypatch, tmp_path):
    executable = tmp_path / "agy.exe"
    executable.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "isolated-local"))
    monkeypatch.setenv("PATH", str(tmp_path))
    _patch_process(monkeypatch, _PipeProcess(b"account-private 1.5.9"))
    assert discover_antigravity_cli().version is None


def test_missing_cli_does_not_spawn(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "isolated-local"))
    monkeypatch.setattr(
        "neuralmeter.antigravity_cli.subprocess.Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected spawn")),
    )
    assert discover_antigravity_cli().executable is None


def test_relative_localappdata_is_not_resolved_against_cwd(monkeypatch, tmp_path):
    local_candidate = tmp_path / "agy" / "bin" / "agy.exe"
    local_candidate.parent.mkdir(parents=True)
    local_candidate.touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", ".")
    monkeypatch.setenv("PATH", ".")
    assert discover_antigravity_cli().executable is None


def test_discovers_official_localappdata_root_without_path(monkeypatch, tmp_path):
    executable = tmp_path / "local" / "agy" / "bin" / "agy.exe"
    executable.parent.mkdir(parents=True)
    executable.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("PATH", ".")
    _patch_process(monkeypatch, _PipeProcess(b"1.5.9"))
    result = discover_antigravity_cli()
    assert result.executable == executable.resolve()
    assert result.version == "1.5.9"


def test_stdout_reads_stop_at_oversize_limit_and_reject_version(monkeypatch):
    process = _PipeProcess(b"x" * (_MAX_VERSION_OUTPUT + 1), exited=False)
    read_sizes = []
    real_read = os.read

    def bounded_read(fd, size):
        read_sizes.append(size)
        return real_read(fd, size)

    monkeypatch.setattr("neuralmeter.antigravity_cli.os.read", bounded_read)
    _patch_process(monkeypatch, process)
    assert _version(Path("C:/trusted/agy.exe")) is None
    assert read_sizes == [_MAX_VERSION_OUTPUT + 1]
    assert process.terminate_calls == 1
    assert process.kill_calls == 0


def test_timeout_cleans_up_only_owned_probe_child_and_joins_reader(monkeypatch):
    process = _PipeProcess(b"", timeout=True, exited=False)
    _patch_process(monkeypatch, process)
    assert _version(Path("C:/trusted/agy.exe")) is None
    assert process.terminate_calls == 1
    assert process.kill_calls == 0


def test_inherited_pipe_writer_does_not_extend_probe_deadline(monkeypatch, tmp_path):
    pid_file = tmp_path / "fixture-writer.pid"
    helper = (
        "import subprocess,sys; "
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'], "
        "stdin=subprocess.DEVNULL,stdout=sys.stdout,stderr=subprocess.DEVNULL); "
        f"open({str(pid_file)!r},'w').write(str(p.pid)); "
        "sys.stdout.write('agy 1.5.9\\n'); sys.stdout.flush()"
    )

    def launch_owned_fixture(argv, **kwargs):
        assert argv[-1] == "--version"
        return _REAL_POPEN(
            [sys.executable, "-c", helper],
            stdin=kwargs["stdin"],
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
            cwd=kwargs["cwd"],
            env=kwargs["env"],
            shell=False,
            bufsize=0,
            creationflags=kwargs.get("creationflags", 0),
        )

    monkeypatch.setattr("neuralmeter.antigravity_cli.subprocess.Popen", launch_owned_fixture)
    started = time.monotonic()
    try:
        assert _version(Path("C:/trusted/agy.exe")) is None
        assert time.monotonic() - started < 2.0
        helper_pid = int(pid_file.read_text(encoding="ascii"))
        import psutil

        assert psutil.pid_exists(helper_pid), "probe must not kill inherited writer/descendant"
    finally:
        if pid_file.exists():
            import psutil

            helper_pid = int(pid_file.read_text(encoding="ascii"))
            if psutil.pid_exists(helper_pid):
                owned_test_helper = psutil.Process(helper_pid)
                owned_test_helper.terminate()
                owned_test_helper.wait(timeout=2)
