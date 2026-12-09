from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import perf_check


class FakeProcess:
    def __init__(
        self,
        pid: int,
        created_at: float,
        children: list[FakeProcess] | None = None,
    ) -> None:
        self.pid = pid
        self.created_at = created_at
        self.descendants = children or []
        self.registry: dict[int, FakeProcess] = {}
        self.alive = True
        self.children_calls = 0
        self.terminate_calls = 0
        self.kill_calls = 0
        self.denied_operations: set[str] = set()

    def _check_access(self, operation: str) -> None:
        if operation in self.denied_operations:
            raise FakePsutil.AccessDenied(self.pid)

    def create_time(self) -> float:
        self._check_access("create_time")
        if not self.is_running():
            raise FakePsutil.NoSuchProcess(self.pid)
        return self.created_at

    def is_running(self) -> bool:
        self._check_access("is_running")
        return self.alive and self.registry.get(self.pid) is self

    def children(self, recursive: bool = False) -> list[FakeProcess]:
        self.children_calls += 1
        self._check_access("children")
        if not self.is_running():
            raise FakePsutil.NoSuchProcess(self.pid)
        return list(self.descendants)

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
        self.process_calls: list[int] = []
        self.access_denied: set[int] = set()
        for process in processes.values():
            process.registry = processes

    def Process(self, pid: int) -> FakeProcess:
        self.process_calls.append(pid)
        if pid in self.access_denied:
            raise self.AccessDenied(pid)
        try:
            process = self.processes[pid]
        except KeyError as exc:
            raise self.NoSuchProcess(pid) from exc
        if not process.is_running():
            raise self.NoSuchProcess(pid)
        return process

    @staticmethod
    def wait_procs(processes: list[FakeProcess], timeout: float) -> tuple[list, list]:
        gone = [process for process in processes if not process.is_running()]
        alive = [process for process in processes if process.is_running()]
        return gone, alive


class FakeLauncher:
    def __init__(self, process: FakeProcess, returncode: int = 0) -> None:
        self.pid = process.pid
        self.process = process
        self.returncode = returncode

    def poll(self) -> int | None:
        return None if self.process.alive else self.returncode

    def wait(self, timeout: float) -> int:
        if self.poll() is None:
            raise subprocess.TimeoutExpired("fake-launcher", timeout)
        return self.returncode


def test_inaccessible_root_is_unknown_and_never_signaled() -> None:
    root = FakeProcess(31, 10.0)
    psutil = FakePsutil({root.pid: root})
    psutil.access_denied.add(root.pid)
    launcher = FakeLauncher(root)
    records = {root.pid: (root.created_at, root)}

    with pytest.raises(perf_check.OwnedTreeUnknownError, match="unknown"):
        perf_check._terminate_owned_tree(launcher, records, psutil)

    assert root.terminate_calls == root.kill_calls == 0


def test_inaccessible_child_is_unknown_and_never_signaled() -> None:
    child = FakeProcess(42, 11.0)
    root = FakeProcess(41, 10.0, [child])
    psutil = FakePsutil({root.pid: root, child.pid: child})
    psutil.access_denied.add(child.pid)
    launcher = FakeLauncher(root)
    records = {root.pid: (root.created_at, root), child.pid: (child.created_at, child)}

    with pytest.raises(perf_check.OwnedTreeUnknownError, match="unknown"):
        perf_check._terminate_owned_tree(launcher, records, psutil)

    assert root.terminate_calls == root.kill_calls == 0
    assert child.terminate_calls == child.kill_calls == 0


def test_inaccessible_child_enumeration_is_unknown() -> None:
    root = FakeProcess(51, 10.0)
    root.denied_operations.add("children")
    psutil = FakePsutil({root.pid: root})
    records: dict = {}

    with pytest.raises(perf_check.OwnedTreeUnknownError, match="unknown"):
        perf_check._record_owned_tree(FakeLauncher(root), records, psutil)

    assert records[root.pid] == (root.created_at, root)


def test_measurement_preserves_scratch_when_owned_tree_is_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = FakeProcess(61, 10.0)
    psutil = FakePsutil({root.pid: root})
    psutil.access_denied.add(root.pid)
    launcher = FakeLauncher(root)
    scratch = tmp_path / "profiler-scratch"

    def create_scratch(prefix: str) -> str:
        assert prefix == "neuralmeter-perf-"
        scratch.mkdir()
        return str(scratch)

    def fail_readiness(*_args, **_kwargs) -> int:
        raise perf_check.OwnedTreeUnknownError(root.pid, "synthetic readiness lookup")

    monkeypatch.setitem(sys.modules, "psutil", psutil)
    monkeypatch.setattr(perf_check.tempfile, "mkdtemp", create_scratch)
    # Launcher started through the Job wrapper; this fake has no job (legacy parent-link path).
    monkeypatch.setattr(perf_check.win_job, "spawn_in_job", lambda *_args, **_kwargs: launcher)
    monkeypatch.setattr(perf_check, "_wait_for_ready_pid", fail_readiness)

    with pytest.raises(perf_check.OwnedTreeUnknownError, match="scratch preserved"):
        perf_check.measure_idle_resources(artifact_dir=tmp_path / "artifacts")

    assert scratch.is_dir()
    assert root.terminate_calls == root.kill_calls == 0


def test_recycled_root_pid_never_replaces_pin_or_adopts_foreign_tree() -> None:
    root_pid = 41
    child_pid = 52
    original_child = FakeProcess(child_pid, 11.0)
    original_root = FakeProcess(root_pid, 10.0, [original_child])
    foreign_child = FakeProcess(63, 31.0)
    foreign_root = FakeProcess(root_pid, 20.0, [foreign_child])
    original_root.alive = False
    records = {
        root_pid: (10.0, original_root),
        child_pid: (11.0, original_child),
    }
    psutil = FakePsutil({root_pid: foreign_root, child_pid: original_child, 63: foreign_child})
    launcher = FakeLauncher(original_root)

    perf_check._record_owned_tree(launcher, records, psutil)
    perf_check._terminate_owned_tree(launcher, records, psutil)

    assert records[root_pid] == (10.0, original_root)
    assert foreign_child.pid not in records
    assert foreign_root.children_calls == 0
    assert foreign_root.terminate_calls == foreign_root.kill_calls == 0
    assert foreign_child.terminate_calls == foreign_child.kill_calls == 0
    assert original_child.terminate_calls == 1
    assert original_child.kill_calls == 0


def test_recycled_child_pid_never_reaches_foreign_process() -> None:
    root_pid = 71
    child_pid = 82
    foreign_child = FakeProcess(child_pid, 30.0)
    original_child = FakeProcess(child_pid, 12.0)
    original_root = FakeProcess(root_pid, 10.0, [foreign_child])
    records = {
        root_pid: (10.0, original_root),
        child_pid: (12.0, original_child),
    }
    psutil = FakePsutil({root_pid: original_root, child_pid: foreign_child})
    launcher = FakeLauncher(original_root)

    perf_check._record_owned_tree(launcher, records, psutil)
    active = perf_check._active_owned(records, psutil)
    perf_check._terminate_owned_tree(launcher, records, psutil)

    assert records[child_pid] == (12.0, original_child)
    assert [process.pid for process in active] == [root_pid]
    assert foreign_child.terminate_calls == foreign_child.kill_calls == 0
    assert original_root.terminate_calls == 1
    assert original_root.kill_calls == 0


def test_launcher_exit_before_first_query_never_adopts_pid(tmp_path: Path) -> None:
    root = FakeProcess(91, 10.0)
    root.alive = False
    launcher = FakeLauncher(root, returncode=7)
    foreign = FakeProcess(root.pid, 20.0)
    psutil = FakePsutil({root.pid: foreign})
    records: dict = {}
    ready_file = tmp_path / "ready.json"
    ready_file.write_text(json.dumps({"nonce": "nonce", "pid": root.pid}), encoding="utf-8")

    with pytest.raises(RuntimeError, match="exit=7"):
        perf_check._wait_for_ready_pid(
            launcher,
            ready_file,
            "nonce",
            psutil,
            records,
            timeout=0.1,
            stderr_path=tmp_path / "stderr.log",
        )

    assert records == {}
    assert psutil.process_calls == []
    assert foreign.children_calls == 0
    assert foreign.terminate_calls == foreign.kill_calls == 0


def test_confirmed_tree_stops_cooperatively_without_forced_cleanup() -> None:
    child = FakeProcess(102, 11.0)
    root = FakeProcess(101, 10.0, [child])
    psutil = FakePsutil({root.pid: root, child.pid: child})
    launcher = FakeLauncher(root)
    records: dict = {}

    perf_check._record_owned_tree(launcher, records, psutil)
    assert set(records) == {root.pid, child.pid}
    assert {process.pid for process in perf_check._active_owned(records, psutil)} == {
        root.pid,
        child.pid,
    }

    root.alive = False
    child.alive = False
    perf_check._terminate_owned_tree(launcher, records, psutil)

    assert root.terminate_calls == root.kill_calls == 0
    assert child.terminate_calls == child.kill_calls == 0
    assert perf_check._active_owned(records, psutil) == []
