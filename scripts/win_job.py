"""Windows Job Object ownership for release/perf harnesses (ctypes, no extra dependency).

A process started with ``spawn_in_job`` is created suspended, assigned to a kill-on-close Job
Object, and only then resumed. Every process it creates afterwards inherits the job, so the
harness can enumerate the owned tree through the job at any time, even after the launcher has
already exited (for example a one-file bootloader that hands off to its child early). Only the
processes of this job are ever terminated. If the job cannot be created or assigned, the spawn
fails closed with ``JobUnavailableError``.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
from ctypes import wintypes

CREATE_SUSPENDED = 0x00000004
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9
JobObjectBasicProcessIdList = 3
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
PROCESS_SUSPEND_RESUME = 0x0800
SYNCHRONIZE = 0x00100000
_PROCESS_ACCESS = PROCESS_TERMINATE | PROCESS_SET_QUOTA | PROCESS_SUSPEND_RESUME | SYNCHRONIZE
_LIST_CAPACITY = 256


class JobUnavailableError(RuntimeError):
    """Job Object ownership cannot be established; the caller must fail closed."""


class IO_COUNTERS(ctypes.Structure):  # noqa: N801 - Win32 structure name
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):  # noqa: N801
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):  # noqa: N801
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class JOBOBJECT_BASIC_PROCESS_ID_LIST(ctypes.Structure):  # noqa: N801
    _fields_ = [
        ("NumberOfAssignedProcesses", wintypes.DWORD),
        ("NumberOfProcessIdsInList", wintypes.DWORD),
        ("ProcessIdList", ctypes.c_size_t * _LIST_CAPACITY),
    ]


_libs: tuple | None = None


def _load_libraries():
    global _libs
    if _libs is not None:
        return _libs
    if os.name != "nt":
        raise JobUnavailableError("Windows Job Objects are only available on Windows")
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    except OSError as exc:
        raise JobUnavailableError(f"kernel32/ntdll unavailable: {exc}") from exc
    handle = wintypes.HANDLE
    kernel32.CreateJobObjectW.restype = handle
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = [
        handle,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [handle, handle]
    kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    kernel32.QueryInformationJobObject.argtypes = [
        handle,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [handle, wintypes.UINT]
    kernel32.OpenProcess.restype = handle
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [handle]
    ntdll.NtResumeProcess.restype = ctypes.c_long
    ntdll.NtResumeProcess.argtypes = [handle]
    _libs = (kernel32, ntdll)
    return _libs


def spawn_in_job(argv, **popen_kwargs) -> JobBoundProcess:
    """Start ``argv`` inside a new kill-on-close Job Object; fail closed if that is impossible."""
    kernel32, ntdll = _load_libraries()
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise JobUnavailableError(f"CreateJobObjectW failed (winerror {ctypes.get_last_error()})")
    try:
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            job, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise JobUnavailableError(
                f"SetInformationJobObject failed (winerror {ctypes.get_last_error()})"
            )
        flags = popen_kwargs.pop("creationflags", 0) | CREATE_SUSPENDED
        popen = subprocess.Popen(argv, creationflags=flags, **popen_kwargs)
    except BaseException:
        kernel32.CloseHandle(job)
        raise
    process = kernel32.OpenProcess(_PROCESS_ACCESS, False, popen.pid)
    try:
        if not process:
            raise JobUnavailableError(f"OpenProcess failed (winerror {ctypes.get_last_error()})")
        if not kernel32.AssignProcessToJobObject(job, process):
            raise JobUnavailableError(
                f"AssignProcessToJobObject failed (winerror {ctypes.get_last_error()})"
            )
        status = ntdll.NtResumeProcess(process)
        if status != 0:
            raise JobUnavailableError(f"NtResumeProcess failed (status {status & 0xFFFFFFFF:#x})")
    except BaseException:
        popen.kill()
        popen.wait(timeout=5)
        if process:
            kernel32.CloseHandle(process)
        kernel32.CloseHandle(job)
        raise
    return JobBoundProcess(popen, job, process)


class JobBoundProcess:
    """A Popen whose descendants are tracked by its Job Object, not by parent links."""

    def __init__(self, popen: subprocess.Popen, job, process) -> None:
        self._popen = popen
        self._job = job
        self._process = process

    @property
    def pid(self) -> int:
        return self._popen.pid

    @property
    def returncode(self) -> int | None:
        return self._popen.returncode

    def poll(self) -> int | None:
        return self._popen.poll()

    def wait(self, timeout: float | None = None) -> int:
        return self._popen.wait(timeout=timeout)

    def kill(self) -> None:
        self._popen.kill()

    def members(self) -> list[int]:
        """Pids currently in the job (launcher and every descendant still alive)."""
        kernel32, _ = _load_libraries()
        if not self._job:
            raise JobUnavailableError("job already closed")
        buffer = JOBOBJECT_BASIC_PROCESS_ID_LIST()
        returned = wintypes.DWORD(0)
        if not kernel32.QueryInformationJobObject(
            self._job,
            JobObjectBasicProcessIdList,
            ctypes.byref(buffer),
            ctypes.sizeof(buffer),
            ctypes.byref(returned),
        ):
            raise JobUnavailableError(
                f"QueryInformationJobObject failed (winerror {ctypes.get_last_error()})"
            )
        if buffer.NumberOfAssignedProcesses > _LIST_CAPACITY:
            raise JobUnavailableError("job member list exceeds the harness capacity")
        return [
            int(buffer.ProcessIdList[index]) for index in range(buffer.NumberOfProcessIdsInList)
        ]

    def terminate_job(self) -> None:
        """Terminate every process of this job (and only those)."""
        kernel32, _ = _load_libraries()
        if not self._job:
            raise JobUnavailableError("job already closed")
        if not kernel32.TerminateJobObject(self._job, 1):
            raise JobUnavailableError(
                f"TerminateJobObject failed (winerror {ctypes.get_last_error()})"
            )

    def close(self) -> None:
        """Close the handles; kill-on-close ends any process still in the job."""
        kernel32, _ = _load_libraries()
        for attr in ("_process", "_job"):
            handle = getattr(self, attr)
            if handle:
                kernel32.CloseHandle(handle)
                setattr(self, attr, None)
