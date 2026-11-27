from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from ctypes import wintypes
from typing import Iterator

BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
PROCESS_POWER_THROTTLING = 4
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1

JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
ERROR_ALREADY_EXISTS = 183
E_ACCESSDENIED = 0x80070005


class _ProcessPowerThrottlingState(ctypes.Structure):
    _fields_ = (
        ("Version", wintypes.ULONG),
        ("ControlMask", wintypes.ULONG),
        ("StateMask", wintypes.ULONG),
    )


class _IoCounters(ctypes.Structure):
    _fields_ = (
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    )


class _JobObjectBasicLimitInformation(ctypes.Structure):
    _fields_ = (
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    )


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    _fields_ = (
        ("BasicLimitInformation", _JobObjectBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    )


class _FlashInfo(ctypes.Structure):
    _fields_ = (
        ("cbSize", wintypes.UINT),
        ("hwnd", wintypes.HWND),
        ("dwFlags", wintypes.DWORD),
        ("uCount", wintypes.UINT),
        ("dwTimeout", wintypes.DWORD),
    )


_dll_dir_lock = threading.Lock()

if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
    _user32 = ctypes.WinDLL("user32.dll", use_last_error=True)

    _get_current_process = _kernel32.GetCurrentProcess
    _get_current_process.argtypes = ()
    _get_current_process.restype = wintypes.HANDLE

    _set_priority_class = _kernel32.SetPriorityClass
    _set_priority_class.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    _set_priority_class.restype = wintypes.BOOL

    _set_process_information = getattr(_kernel32, "SetProcessInformation", None)
    if _set_process_information is not None:
        _set_process_information.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
        )
        _set_process_information.restype = wintypes.BOOL

    _create_job_object = _kernel32.CreateJobObjectW
    _create_job_object.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    _create_job_object.restype = wintypes.HANDLE

    _set_information_job_object = _kernel32.SetInformationJobObject
    _set_information_job_object.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
    )
    _set_information_job_object.restype = wintypes.BOOL

    _assign_process_to_job_object = _kernel32.AssignProcessToJobObject
    _assign_process_to_job_object.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _assign_process_to_job_object.restype = wintypes.BOOL

    _terminate_job_object = _kernel32.TerminateJobObject
    _terminate_job_object.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _terminate_job_object.restype = wintypes.BOOL

    _create_mutex = _kernel32.CreateMutexW
    _create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    _create_mutex.restype = wintypes.HANDLE

    _set_dll_directory = _kernel32.SetDllDirectoryW
    _set_dll_directory.argtypes = (wintypes.LPCWSTR,)
    _set_dll_directory.restype = wintypes.BOOL

    _close_handle = _kernel32.CloseHandle
    _close_handle.argtypes = (wintypes.HANDLE,)
    _close_handle.restype = wintypes.BOOL

    _get_parent = _user32.GetParent
    _get_parent.argtypes = (wintypes.HWND,)
    _get_parent.restype = wintypes.HWND

    _flash_window_ex = _user32.FlashWindowEx
    _flash_window_ex.argtypes = (ctypes.POINTER(_FlashInfo),)
    _flash_window_ex.restype = wintypes.BOOL

    _set_process_dpi_aware = _user32.SetProcessDPIAware
    _set_process_dpi_aware.argtypes = ()
    _set_process_dpi_aware.restype = wintypes.BOOL


class ProcessJob:
    """Per-session Windows Job Object that kills the entire child tree on terminate or close."""

    def __init__(self) -> None:
        self._handle: int | None = None
        if os.name != "nt":
            return
        try:
            handle = _create_job_object(None, None)
            if not handle:
                return
            info = _JobObjectExtendedLimitInformation()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = _set_information_job_object(
                handle,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                _close_handle(handle)
                return
            self._handle = int(handle)
        except (AttributeError, OSError, ValueError):
            self._handle = None

    def assign(self, process: subprocess.Popen[bytes]) -> bool:
        if os.name != "nt" or not self._handle:
            return False
        handle = getattr(process, "_handle", None)
        if handle is None:
            return False
        try:
            return bool(_assign_process_to_job_object(wintypes.HANDLE(self._handle), wintypes.HANDLE(int(handle))))
        except (AttributeError, OSError, ValueError):
            return False

    def terminate(self, exit_code: int = 1) -> None:
        if os.name != "nt" or not self._handle:
            return
        try:
            _terminate_job_object(wintypes.HANDLE(self._handle), wintypes.UINT(exit_code))
        except (AttributeError, OSError, ValueError):
            pass

    def close(self) -> None:
        handle = self._handle
        self._handle = None
        if os.name != "nt" or not handle:
            return
        try:
            _close_handle(wintypes.HANDLE(handle))
        except (AttributeError, OSError, ValueError):
            pass


class SingleInstanceGuard:
    """Cross-process Windows named mutex scoped to the app's data directory."""

    def __init__(self, scope_key: str) -> None:
        digest = hashlib.sha256(scope_key.lower().encode("utf-8")).hexdigest()[:24]
        self.mutex_name = f"Local\\CinemaWatcher_{digest}"
        self._handle: int | None = None

    def acquire(self) -> bool:
        if os.name != "nt":
            return True
        try:
            handle = _create_mutex(None, False, self.mutex_name)
            if not handle:
                return True
            last_error = ctypes.get_last_error()
            if last_error == ERROR_ALREADY_EXISTS:
                _close_handle(handle)
                return False
            self._handle = int(handle)
            return True
        except (AttributeError, OSError, ValueError):
            return True

    def release(self) -> None:
        handle = self._handle
        self._handle = None
        if os.name != "nt" or not handle:
            return
        try:
            _close_handle(wintypes.HANDLE(handle))
        except (AttributeError, OSError, ValueError):
            pass


@contextmanager
def external_process_dll_context() -> Iterator[None]:
    """Temporarily restore default Windows DLL search path when launching external EXEs from PyInstaller."""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        yield
        return
    meipass = getattr(sys, "_MEIPASS", None)
    with _dll_dir_lock:
        try:
            _set_dll_directory(None)
        except (AttributeError, OSError):
            pass
        try:
            yield
        finally:
            if meipass:
                try:
                    _set_dll_directory(str(meipass))
                except (AttributeError, OSError):
                    pass


def _apply_to_handle(handle: int) -> None:
    if os.name != "nt" or not handle:
        return
    try:
        _set_priority_class(wintypes.HANDLE(handle), BELOW_NORMAL_PRIORITY_CLASS)
        if _set_process_information is not None:
            state = _ProcessPowerThrottlingState(
                PROCESS_POWER_THROTTLING_CURRENT_VERSION,
                PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
                PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
            )
            _set_process_information(
                wintypes.HANDLE(handle),
                PROCESS_POWER_THROTTLING,
                ctypes.byref(state),
                ctypes.sizeof(state),
            )
    except (AttributeError, OSError, ValueError):
        pass


def apply_low_impact_to_current_process() -> None:
    if os.name != "nt":
        return
    try:
        handle = _get_current_process()
    except (AttributeError, OSError):
        return
    if handle:
        _apply_to_handle(int(handle))


def apply_low_impact_to_subprocess(process: subprocess.Popen[bytes], job: ProcessJob | None = None) -> None:
    handle = getattr(process, "_handle", None)
    if handle is None:
        return
    _apply_to_handle(int(handle))
    if job is not None:
        job.assign(process)


def enable_dpi_awareness() -> None:
    """Request sharp HiDPI rendering on Windows before creating Tk root."""
    if os.name != "nt":
        return
    try:
        shcore = ctypes.WinDLL("shcore.dll", use_last_error=True)
        set_awareness = shcore.SetProcessDpiAwareness
        set_awareness.argtypes = (ctypes.c_int,)
        set_awareness.restype = ctypes.c_long
        hr = int(set_awareness(1))
        if hr == 0 or (hr & 0xFFFFFFFF) == E_ACCESSDENIED:
            return
    except (AttributeError, OSError):
        pass
    try:
        _set_process_dpi_aware()
    except (AttributeError, OSError):
        pass


def flash_window_handle(hwnd: int) -> None:
    if os.name != "nt" or not hwnd:
        return
    try:
        target = _get_parent(wintypes.HWND(hwnd)) or wintypes.HWND(hwnd)
        info = _FlashInfo(
            ctypes.sizeof(_FlashInfo),
            target,
            0x00000003 | 0x0000000C,
            3,
            0,
        )
        _flash_window_ex(ctypes.byref(info))
    except (AttributeError, OSError, ValueError):
        pass
