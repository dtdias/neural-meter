"""Job Object ownership for the release smoke / perf harnesses.

Unit tests simulate ctypes failures; the real test starts a launcher that spawns a grandchild and
exits at once, then proves the grandchild is still owned through the job and is terminated.
"""

from __future__ import annotations

import subprocess
import sys
import time
from types import SimpleNamespace

import psutil
import pytest

from scripts import perf_check

win_job = perf_check.win_job

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects")


def test_job_creation_failure_fails_closed_without_starting_a_process(monkeypatch):
    class FakeKernel32:
        def CreateJobObjectW(self, *_args):  # noqa: N802 - Win32 name
            return 0

    monkeypatch.setattr(win_job, "_load_libraries", lambda: (FakeKernel32(), SimpleNamespace()))

    def refuse(*_args, **_kwargs):
        raise AssertionError("no process may start without a job")

    monkeypatch.setattr(win_job.subprocess, "Popen", refuse)
    with pytest.raises(win_job.JobUnavailableError, match="CreateJobObjectW"):
        win_job.spawn_in_job([sys.executable, "-c", "pass"])


def test_members_query_failure_is_unknown_ownership(monkeypatch):
    class Launcher:
        pid = 4242

        def members(self):
            raise win_job.JobUnavailableError("QueryInformationJobObject failed")

    with pytest.raises(perf_check.OwnedTreeUnknownError, match="job membership query"):
        perf_check._pin_job_members(Launcher(), {}, psutil)


def test_exited_launcher_keeps_job_members_pinned_without_error(monkeypatch):
    class NoSuchProcess(Exception):
        pass

    class FakeProcess:
        def __init__(self, pid):
            if pid == 999:
                raise NoSuchProcess()
            self.pid = pid

        def create_time(self):
            return 1000.0 + self.pid

    fake_psutil = SimpleNamespace(Process=FakeProcess, NoSuchProcess=NoSuchProcess)

    class Launcher:
        pid = 100

        def members(self):
            return [200, 999, 300]

        def poll(self):
            return 0  # launcher already exited

        returncode = 0

    records: dict = {}
    perf_check._record_owned_tree(Launcher(), records, fake_psutil)
    assert sorted(records) == [200, 300]
    assert records[200][0] == 1200.0


def test_real_grandchild_is_owned_after_launcher_exits_and_is_terminated(tmp_path):
    grandchild_code = "import time; time.sleep(120)"
    launcher_code = (
        "import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild_code!r}])\n"
        "print('spawned', flush=True)\n"
    )
    launcher = win_job.spawn_in_job(
        [sys.executable, "-c", launcher_code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    records: dict = {}
    try:
        # The launcher exits right after spawning its grandchild: the early-exit case.
        assert launcher.wait(timeout=30) == 0
        perf_check._record_owned_tree(launcher, records, psutil)
        owned_grandchildren = [pid for pid in records if pid != launcher.pid]
        assert owned_grandchildren, "grandchild must be owned through the job after launcher exit"
        grandchild = records[owned_grandchildren[0]][1]
        assert grandchild.is_running()
        assert launcher.pid not in records or not psutil.pid_exists(launcher.pid)
        perf_check._terminate_owned_tree(launcher, records, psutil)
        # _terminate_owned_tree already proved the job empty before closing its handles.
        assert not psutil.pid_exists(owned_grandchildren[0]), "job termination must reach it"
    finally:
        for pid in list(records):
            if psutil.pid_exists(pid):
                try:
                    psutil.Process(pid).kill()
                except psutil.Error:
                    pass
        try:
            launcher.close()
        except (win_job.JobUnavailableError, OSError):
            pass


def test_terminate_only_touches_job_members(tmp_path):
    """An unrelated process started outside the job survives the job termination."""
    bystander = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    launcher = win_job.spawn_in_job(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while launcher.pid not in launcher.members() and time.monotonic() < deadline:
            time.sleep(0.05)
        records: dict = {}
        perf_check._record_owned_tree(launcher, records, psutil)
        perf_check._terminate_owned_tree(launcher, records, psutil)
        assert launcher.poll() is not None
        assert bystander.poll() is None, "processes outside the job must not be terminated"
    finally:
        bystander.kill()
        bystander.wait(timeout=5)
