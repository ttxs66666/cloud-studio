"""Native Windows task identity and containment; no process-name or PPID guesses."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as w
import os
import subprocess
import time

from launcher import WindowsJob, CREATE_SUSPENDED


class TaskJob(WindowsJob):
    def __init__(self):
        super().__init__()
        self.k.QueryInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                    w.DWORD, ctypes.POINTER(w.DWORD)]

    def members(self, current=False):
        # BasicProcessIdList is two DWORDs followed by ULONG_PTR process IDs.
        count = 64
        while count <= 65536:
            data = ctypes.create_string_buffer(8 + count * ctypes.sizeof(ctypes.c_size_t))
            if self.k.QueryInformationJobObject(None if current else self.handle, 3, data,
                                               len(data), None):
                length = ctypes.c_ulong.from_buffer(data, 4).value
                return set((ctypes.c_size_t * length).from_buffer(data, 8))
            error = ctypes.get_last_error()
            if error != 234:  # ERROR_MORE_DATA
                raise ctypes.WinError(error)
            count *= 2
        raise OSError("Job process list exceeds safety bound")

    def terminate(self):
        self.k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        self.k.OpenProcess.restype = w.HANDLE
        self.k.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
        self.k.WaitForSingleObject.restype = w.DWORD
        handles = []
        try:
            # Wait for descendant handle cleanup as well as the root. Job active
            # count can reach zero while termination is still releasing resources.
            for pid in self.members():
                handle = self.k.OpenProcess(0x100000, False, pid)
                if handle:
                    handles.append(handle)
            if not self.k.TerminateJobObject(self.handle, 1):
                raise ctypes.WinError(ctypes.get_last_error())
            deadline = time.monotonic() + 5
            for handle in handles:
                remaining = max(0, int(1000 * (deadline - time.monotonic())))
                if self.k.WaitForSingleObject(handle, remaining) != 0:
                    return False
            while self.members() and time.monotonic() < deadline:
                time.sleep(.02)
            return not self.members()
        finally:
            for handle in handles:
                self.k.CloseHandle(handle)

    def cpu_time_seconds(self):
        class Accounting(ctypes.Structure):
            _fields_ = [(name, ctypes.c_longlong) for name in ("user", "kernel", "period_user", "period_kernel")] + [
                (name, w.DWORD) for name in ("faults", "total", "active", "terminated")]
        data = Accounting()
        if not self.k.QueryInformationJobObject(self.handle, 1, ctypes.byref(data), ctypes.sizeof(data), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return (data.user + data.kernel) / 10_000_000


def current_job_members():
    """Query the launcher's existing job, including when no submitted task is active."""
    query = object.__new__(TaskJob)
    query.k = ctypes.WinDLL("kernel32", use_last_error=True)
    query.k.QueryInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                w.DWORD, ctypes.POINTER(w.DWORD)]
    return query.members(current=True)


def spawn(argv, **kwargs):
    """Contain the suspended child before its first user instruction executes."""
    job = TaskJob()
    process = None
    try:
        process = subprocess.Popen(argv, creationflags=CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW,
                                   stdin=kwargs.pop("stdin", subprocess.DEVNULL), **kwargs)
        job.assign_and_resume(process)
        return process, job
    except BaseException:
        if process is not None:
            process.kill()
            process.wait(timeout=5)
        job.close()
        raise


def process_info(pid, job_handle):
    """Read one live process by handle; creation timestamp disambiguates PID reuse."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    k.OpenProcess.restype = w.HANDLE
    k.CloseHandle.argtypes = [w.HANDLE]
    k.GetProcessTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4
    k.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
    k.IsProcessInJob.argtypes = [w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)]
    handle = k.OpenProcess(0x1000 | 0x10, False, pid)
    if not handle:
        return None
    try:
        member = w.BOOL()
        if not k.IsProcessInJob(handle, job_handle, ctypes.byref(member)) or not member.value:
            return None
        created, exited, kernel, user = (w.FILETIME() for _ in range(4))
        if not k.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                 ctypes.byref(kernel), ctypes.byref(user)):
            return None
        ticks = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime
        name = ctypes.create_unicode_buffer(32768)
        length = w.DWORD(len(name))
        k.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(length))
        result = {"pid": pid, "name": os.path.basename(name.value),
                  "creation_time_100ns": ticks(created),
                  "cpu_time_seconds": (ticks(kernel) + ticks(user)) / 10_000_000}
        class Counters(ctypes.Structure):
            _fields_ = [("cb", w.DWORD), ("faults", w.DWORD)] + [
                (field, ctypes.c_size_t) for field in ("peak_ws", "working_set", "peak_paged", "paged",
                                                     "peak_nonpaged", "nonpaged", "pagefile", "peak_pagefile")]
        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        ps = ctypes.WinDLL("psapi", use_last_error=True)
        ps.GetProcessMemoryInfo.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD]
        if ps.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            result["working_set_bytes"] = counters.working_set
        return result
    finally:
        k.CloseHandle(handle)


def system_status():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    class Memory(ctypes.Structure):
        _fields_ = [("length", w.DWORD), ("load", w.DWORD)] + [
            (field, ctypes.c_ulonglong) for field in ("total", "free", "total_page", "free_page",
                                                     "total_virtual", "free_virtual", "extended")]
    mem = Memory()
    mem.length = ctypes.sizeof(mem)
    if not k.GlobalMemoryStatusEx(ctypes.byref(mem)):
        raise ctypes.WinError(ctypes.get_last_error())
    def sample():
        idle, kernel, user = (w.FILETIME() for _ in range(3))
        if not k.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            raise ctypes.WinError(ctypes.get_last_error())
        ticks = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime
        return ticks(idle), ticks(kernel) + ticks(user)
    first = sample()
    time.sleep(.1)
    last = sample()
    elapsed = last[1] - first[1]
    cpu = max(0, min(100, 100 * (1 - (last[0] - first[0]) / elapsed))) if elapsed else None
    return {"cpu": {"usage_percent": round(cpu, 1) if cpu is not None else None,
                    "logical_processors": os.cpu_count(), "sample_seconds": .1},
            "memory": {"total_bytes": mem.total, "free_bytes": mem.free}}
