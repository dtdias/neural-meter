"""Owned-tree pinning when the launcher exits during child enumeration (fail-closed rules)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import perf_check  # noqa: E402


class _NoSuchProcess(Exception):
    pass


class _Root:
    """Launcher process: identity is readable; children() can be made to fail on demand."""

    def __init__(self, pid: int):
        self.pid = pid
        self.children_fail = False
        self.running = True

    def create_time(self) -> float:
        return 1000.0

    def children(self, recursive: bool = True):
        if self.children_fail:
            raise _NoSuchProcess()
        return []

    def is_running(self) -> bool:
        if not self.running:
            raise _NoSuchProcess()
        return True


class _Launcher:
    pid = 4242
    returncode = None

    def poll(self):
        return None


@pytest.fixture
def root():
    return _Root(4242)


@pytest.fixture
def fake_psutil(root):
    return SimpleNamespace(Process=lambda pid: root, NoSuchProcess=_NoSuchProcess)


def test_root_pinned_by_earlier_call_then_exits_is_normal_shutdown(root, fake_psutil):
    records: dict = {}
    perf_check._record_owned_tree(_Launcher(), records, fake_psutil)  # first call: live root
    assert 4242 in records
    # Second observation: the launcher exits while its children are being enumerated.
    root.children_fail = True
    root.running = False
    perf_check._record_owned_tree(_Launcher(), records, fake_psutil)  # must return, not raise
    assert 4242 in records  # earlier pin kept; _active_owned verifies it by identity
    assert perf_check._active_owned(records, fake_psutil) == []


def test_root_first_seen_when_children_fail_stays_unknown(root, fake_psutil):
    root.children_fail = True
    with pytest.raises(perf_check.OwnedTreeUnknownError, match="launcher disappeared"):
        perf_check._record_owned_tree(_Launcher(), {}, fake_psutil)


def test_unpinned_launcher_disappearance_still_fails_closed():
    def process_factory(pid):
        raise _NoSuchProcess()

    gone = SimpleNamespace(Process=process_factory, NoSuchProcess=_NoSuchProcess)
    with pytest.raises(perf_check.OwnedTreeUnknownError):
        perf_check._record_owned_tree(_Launcher(), {}, gone)
