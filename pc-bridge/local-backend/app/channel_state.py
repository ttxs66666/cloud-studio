"""Advisory, atomic channel status and small credential-free diagnostics."""
from __future__ import annotations

import ctypes
import errno
import json
import os
from pathlib import Path
import time
import traceback


RETRY_DELAYS = (0, 0.025, 0.05, 0.1)


def diagnostic(stage, exc):
    """Never include exception text, source lines, arguments or frame locals."""
    frames = traceback.extract_tb(exc.__traceback__, limit=6)
    return json.dumps({
        "stage": stage, "type": type(exc).__name__,
        "errno": exc.errno if isinstance(exc, OSError) else None,
        "winerror": getattr(exc, "winerror", None) if isinstance(exc, OSError) else None,
        "locations": ["%s:%d:%s" % (Path(f.filename).name, f.lineno, f.name) for f in frames],
    }, separators=(",", ":"))


def report_failure(stage, exc):
    # A broken console must not interrupt ownership cleanup or status handling.
    try:
        print("Channel diagnostic " + diagnostic(stage, exc), flush=True)
    except Exception:
        pass


def sharing_conflict(exc):
    return isinstance(exc, OSError) and (
        getattr(exc, "winerror", None) in (5, 32, 33) or
        exc.errno in (errno.EACCES, errno.EPERM, errno.EBUSY))


def atomic_replace(source, destination):
    if os.name != "nt":
        os.replace(source, destination)
        return
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.ReplaceFileW.argtypes = [w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                                   ctypes.c_void_p, ctypes.c_void_p]
    kernel.ReplaceFileW.restype = w.BOOL
    # Unlike MoveFileExW (os.replace), ReplaceFileW can replace an existing
    # destination while a cooperating FILE_SHARE_DELETE reader holds it open.
    if kernel.ReplaceFileW(str(destination), str(source), None, 0, None, None):
        return
    error = ctypes.get_last_error()
    if error == 2:  # Initial publication: ReplaceFileW needs an existing target.
        os.replace(source, destination)
        return
    raise ctypes.WinError(error)


def _open_shared(path):
    if os.name != "nt":
        return Path(path).open("r", encoding="utf-8-sig")
    import msvcrt
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p,
                                  w.DWORD, w.DWORD, w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    # Readers allow atomic rename/delete while their old inode remains readable.
    handle = kernel.CreateFileW(str(Path(path).resolve()), 0x80000000, 1 | 2 | 4,
                                None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    try:
        return os.fdopen(fd, "r", encoding="utf-8-sig")
    except BaseException:
        os.close(fd)
        raise


def read_status(path):
    """Read a coherent status object, sharing delete access on Windows.

    Missing status returns not_started. Persistent unreadable/invalid status raises
    after bounded retries; callers must not turn it into a false connected state.
    """
    for index, delay in enumerate(RETRY_DELAYS):
        if delay:
            time.sleep(delay)
        try:
            with _open_shared(path) as stream:
                data = json.load(stream)
            if not isinstance(data, dict):
                raise ValueError("Status must be an object.")
            return data
        except FileNotFoundError:
            return {"state": "not_started"}
        except (OSError, ValueError) as exc:
            if index == len(RETRY_DELAYS) - 1 or not (
                    sharing_conflict(exc) or isinstance(exc, ValueError)):
                raise


class StatusPublisher:
    """A failed status snapshot must never bring down a working channel."""
    def __init__(self, path):
        self.path = Path(path)
        self.temporary = self.path.with_name("status.%d.tmp" % os.getpid())
        self.failed = False
        self.last_warning = None

    def publish(self, data):
        stage = "status.serialize"
        try:
            payload = json.dumps(data, indent=2)
            for index, delay in enumerate(RETRY_DELAYS):
                if delay:
                    time.sleep(delay)
                try:
                    stage = "status.write"
                    self.temporary.write_text(payload, encoding="utf-8")
                    stage = "status.replace"
                    atomic_replace(self.temporary, self.path)
                    break
                except OSError as exc:
                    if not sharing_conflict(exc) or index == len(RETRY_DELAYS) - 1:
                        raise
            if self.failed:
                try:
                    print("Channel status publication recovered.", flush=True)
                except Exception:
                    pass
            self.failed = False
            return True
        except Exception as exc:
            self.failed = True
            now = time.monotonic()
            if self.last_warning is None or now - self.last_warning >= 60:
                self.last_warning = now
                report_failure(stage, exc)
            return False
        finally:
            try:
                self.temporary.unlink(missing_ok=True)
            except Exception:
                pass
