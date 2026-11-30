"""Authenticated, loopback-only Windows bridge. Python 3.11; standard library only."""
from __future__ import annotations

import argparse
import atexit
import base64
import binascii
import ctypes
import hashlib
import hmac
import json
import ntpath
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from task_runtime import spawn as spawn_task, system_status, process_info, current_job_members
import transfer_bulk
import worker_stream

MAX_BODY = 8 * 1024 * 1024
MAX_CHUNK = 1024 * 1024
MAX_OUTPUT = 1_000_000  # Even worst-case JSON escaping stays below the 8 MiB body cap.
MAX_COMMANDS = 4
MAX_TRANSFERS = 64
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
REPARSE = 0x400
RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$", re.I)


class BridgeError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def integer(value, name, low=0, high=None):
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
        raise BridgeError(f"Invalid {name}")
    return value


def checked_path(value, *, existing=False):
    """Reject device namespaces, ADS, ambiguous Win32 names and reparse ancestors."""
    if not isinstance(value, str) or not value or "\x00" in value:
        raise BridgeError("An absolute Windows path is required")
    value = value.replace("/", "\\")
    if value.startswith(("\\\\?\\", "\\\\.\\", "\\??\\")):
        raise BridgeError("Device and extended paths are not permitted")
    drive, tail = ntpath.splitdrive(value)
    if not drive or not (tail.startswith("\\") or (drive.startswith("\\\\") and not tail)):
        raise BridgeError("An absolute drive or UNC share path is required")
    if drive.startswith("\\\\"):
        share = drive[2:].split("\\")
        if len(share) != 2 or not all(share) or any(c in drive for c in ':*?"<>|'):
            raise BridgeError("Invalid UNC share")
    elif not re.fullmatch(r"[A-Za-z]:", drive):
        raise BridgeError("Invalid drive")
    for component in tail.split("\\"):
        if component in ("", ".", ".."):
            continue
        if (component[-1] in " ." or any(ord(c) < 32 or c in ':*?"<>|' for c in component)
                or RESERVED.fullmatch(component.split(".", 1)[0])):
            raise BridgeError("Unsafe Windows path component")
    # Walk each existing ancestor, including the drive/share root. lstat never follows
    # the final link. Do this BEFORE normalizing '..': a junction or ordinary file
    # followed by '..' must not disappear from the security check.
    current = drive + "\\"
    components = [""] + [p for p in tail.split("\\") if p]
    for index, component in enumerate(components):
        if component:
            current = ntpath.normpath(ntpath.join(current, component))
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & REPARSE:
            raise BridgeError("Links and reparse points are not permitted")
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise BridgeError("Special files are not permitted")
        if index < len(components) - 1 and not stat.S_ISDIR(info.st_mode):
            raise BridgeError("An intermediate path component is not a directory")
    path = ntpath.normpath(value)
    if existing and not os.path.exists(path):
        raise BridgeError("Path does not exist", 404)
    return path


def sha256_file(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def powershell_args(command):
    prefix = ("$ProgressPreference = 'SilentlyContinue'; [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
              "$OutputEncoding = [Console]::OutputEncoding; "
              "$global:LASTEXITCODE = 0; $ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; ")
    wrapped = prefix + "try { & {\n" + command + ("\n}; if (-not $?) { if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; exit 1 }; "
                                                  "exit $LASTEXITCODE } catch { [Console]::Error.WriteLine($_.ToString()); exit 1 }")
    encoded = base64.b64encode(wrapped.encode("utf-16le")).decode("ascii")
    return ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-InputFormat", "Text", "-OutputFormat", "Text", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]


def child_environment(env):
    if env is not None and (not isinstance(env, dict) or any(
            not isinstance(key, str) or not key or "=" in key or "\x00" in key or
            not isinstance(value, str) or "\x00" in value for key, value in env.items())):
        raise BridgeError("env must map valid environment names to strings without NUL")
    # Normalize both inherited and supplied names: Windows treats names without
    # regard to case, and an override must never leave competing Path/PATH keys.
    result = {key.upper(): value for key, value in os.environ.items()}
    result["PYTHONIOENCODING"] = "utf-8"
    result.update({key.upper(): value for key, value in (env or {}).items()})
    return result


def terminate_tree(process_or_pid):
    """Taskkill reports tree cleanup; parent exit is checked independently."""
    pid = process_or_pid.pid if hasattr(process_or_pid, "pid") else process_or_pid
    result = subprocess.run(["taskkill.exe", "/PID", str(pid), "/T", "/F"], capture_output=True,
                            timeout=15, creationflags=NO_WINDOW)
    if hasattr(process_or_pid, "wait"):
        try:
            process_or_pid.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        exited = process_or_pid.poll() is not None
    else:
        exited = not pid_alive(pid)
    return {"terminated": exited, "tree_termination_reported": result.returncode == 0,
            "taskkill_exit_code": result.returncode}


def pid_alive(pid):
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)
    if not handle:
        # Access denied is evidence of an existing process, not a successful kill.
        return ctypes.get_last_error() == 5
    try:
        code = ctypes.c_ulong()
        if not kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
            return True
        return code.value == 259
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


class Worker:
    def mutation_commit(self):
        return nullcontext()

    def __init__(self, config):
        self.workspace = checked_path(config["workspace"])
        self.state_dir = checked_path(config["state_dir"])
        os.makedirs(self.workspace, exist_ok=True)
        os.makedirs(self.state_dir, exist_ok=True)
        checked_path(self.workspace, existing=True)
        checked_path(self.state_dir, existing=True)
        self.lock = threading.RLock()
        self.commands = {}
        self.scripts = {}
        self.tasks = {}
        self.transfers = {}
        self.command_slots = threading.BoundedSemaphore(MAX_COMMANDS)
        self.closed = False

    def _refresh_tasks(self):
        """Job membership survives parent exit and cannot accidentally adopt a reused PID."""
        for task in self.tasks.values():
            try:
                task["members"] = task["job"].members() if task["job"].handle else set()
                if task["job"].handle:
                    task["cpu_time_seconds"] = task["job"].cpu_time_seconds()
                task["membership_verified"] = True
            except OSError:
                task["membership_verified"] = False
                if task["status"] not in ("timed_out", "cancelled"):
                    task["status"] = "unknown"
                continue
            code = task["process"].poll()
            if task["status"] not in ("timed_out", "cancelled"):
                task["status"] = ("unknown" if task.get("cancel_unverified") else "running" if task["members"] else
                                  "unknown" if code is None else "succeeded" if code == 0 else "failed")
            if not task["members"] and code is not None:
                task.setdefault("finished_at", time.time())
                task["job"].close()
        completed = [t for t in self.tasks.values() if t.get("finished_at") and not t.get("in_request")]
        for task in sorted(completed, key=lambda t: t["finished_at"])[:-32]:
            self.tasks.pop(task["task_id"], None)
            if self.scripts.get(task["pid"]) is task:
                self.scripts.pop(task["pid"], None)

    def _register_task(self, process, job, kind, log_path, **extra):
        self._refresh_tasks()
        task = {"task_id": uuid.uuid4().hex, "pid": process.pid, "process": process,
                "job": job, "kind": kind, "log_path": log_path, "status": "running",
                "members": {process.pid}, "membership_verified": True, "started_at": time.time(), **extra}
        self.tasks[task["task_id"]] = task
        return task

    def _task_summary(self, task, details=False, bridge_members=None):
        members = task["members"]
        if bridge_members is not None:
            members = members & bridge_members
        result = {key: task[key] for key in ("task_id", "pid", "kind", "log_path", "status", "started_at")}
        result.update(exit_code=task["process"].poll(), process_count=len(members),
                      membership_verified=task["membership_verified"],
                      cpu_time_seconds=task.get("cpu_time_seconds", 0))
        for key in ("script_path", "program", "finished_at"):
            if key in task:
                result[key] = task[key]
        infos = ([info for pid in sorted(members)
                  if (info := process_info(pid, task["job"].handle)) is not None]
                 if task["job"].handle else [])
        result["working_set_bytes"] = sum(info.get("working_set_bytes", 0) for info in infos)
        if details:
            # Recheck the handle-backed job after reading process counters to reject
            # a PID which exited and was reused during the status snapshot.
            try:
                live = task["job"].members() if task["job"].handle else set()
            except OSError:
                live = set()
            result["processes"] = [info for info in infos if info["pid"] in live]
        return result

    def _cancel_task(self, task, timed_out=False):
        self._refresh_tasks()
        if not task["members"] and task["membership_verified"]:
            return {"task_id": task["task_id"], "pid": task["pid"], "status": task["status"],
                    "terminated": False, "tree_termination_reported": False}
        try:
            verified = task["job"].terminate()
            task["process"].wait(timeout=5)
            result = {"terminated": verified, "tree_termination_reported": verified}
        except (OSError, subprocess.TimeoutExpired) as exc:
            verified = False
            result = {"terminated": False, "tree_termination_reported": False, "error": str(exc)}
        task["status"] = ("timed_out" if timed_out else "cancelled") if verified else "unknown"
        task["cancel_unverified"] = not verified
        self._refresh_tasks()
        result.update(task_id=task["task_id"], pid=task["pid"], status=task["status"])
        return result

    def rpc(self, method, params):
        allowed = {"execute_command", "start_task", "stop_task", "run_script", "mkdir", "list_dir", "read_log", "check_status", "kill_process", "fs_write_many", "fs_read_many",
                   "fs_stat", "fs_list", "fs_mkdir", "fs_read", "fs_open_write", "fs_write_chunk", "fs_commit", "fs_abort"}
        if method not in allowed:
            raise BridgeError("Unknown method", 404)
        if not isinstance(params, dict):
            raise BridgeError("params must be an object")
        try:
            return getattr(self, method)(**params)
        except TypeError as exc:
            raise BridgeError("Invalid method parameters") from exc

    def execute_command(self, command, working_dir=None, env=None, timeout=60, max_output_chars=200000):
        if not isinstance(command, str) or not command or "\x00" in command:
            raise BridgeError("command must be a nonempty string without NUL")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 86400:
            raise BridgeError("timeout must be between 0 and 86400 seconds")
        integer(max_output_chars, "max_output_chars", 0, 10_000_000)
        output_limit = min(max_output_chars, MAX_OUTPUT)
        cwd = checked_path(self.workspace if working_dir is None else working_dir, existing=True)
        if not os.path.isdir(cwd):
            raise BridgeError("working_dir is not a directory")
        child_env = child_environment(env)
        if not self.command_slots.acquire(blocking=False):
            return {"stdout": "", "stderr": "", "exit_code": None, "execution_state": "not_started", "task_id": None,
                    "truncated": False, "error": "Command concurrency limit reached"}
        process = None
        task = None
        log = None
        output = {"stdout": bytearray(), "stderr": bytearray()}
        state = {"remaining": output_limit * 4, "truncated": False}
        output_lock = threading.Lock()
        readers = []
        try:
            with self.lock:
                if self.closed:
                    raise BridgeError("Worker is shutting down", 503)
                if hasattr(self, '_assert_request_active'):
                    self._assert_request_active()
                log_path = checked_path(os.path.join(self.state_dir, f"command-{uuid.uuid4().hex}.log"))
                log = open(log_path, "xb")
                process, job = spawn_task(powershell_args(command), cwd=cwd, env=child_env,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                task = self._register_task(process, job, "command", log_path, in_request=True)
                self.commands[process.pid] = process
            def drain(stream, name):
                try:
                    while True:
                        chunk = stream.read(16384)
                        if not chunk:
                            break
                        with output_lock:
                            # Retain a stable bounded command log even when inline
                            # output is suppressed. Keep draining after the cap.
                            try:
                                log.write(chunk[:max(0, MAX_OUTPUT - log.tell())])
                                log.flush()
                            except OSError:
                                state["log_incomplete"] = True
                            take = min(len(chunk), state["remaining"])
                            output[name].extend(chunk[:take])
                            state["remaining"] -= take
                            if take != len(chunk):
                                state["truncated"] = True
                except (OSError, ValueError):
                    pass
            for name in output:
                thread = threading.Thread(target=drain, args=(getattr(process, name), name), daemon=True)
                thread.start()
                readers.append(thread)
            timed_out = False
            cleanup = None
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    with self.lock:
                        cleanup = self._cancel_task(task, timed_out=True)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    cleanup = {"terminated": process.poll() is not None, "tree_termination_reported": False, "error": str(exc)}
            # A descendant can inherit a pipe after the PowerShell parent exits.
            # Bound drain joins, then kill a still-live submitted tree when possible.
            deadline = time.monotonic() + 3
            for thread in readers:
                thread.join(max(0, deadline - time.monotonic()))
            incomplete = any(t.is_alive() for t in readers)
            with output_lock:
                stdout = bytes(output["stdout"]).decode("utf-8", "replace")
                stderr = bytes(output["stderr"]).decode("utf-8", "replace")
                truncated = state["truncated"] or incomplete or len(stdout) + len(stderr) > output_limit
            stdout = stdout[:output_limit]
            stderr = stderr[:max(0, output_limit - len(stdout))]
            result = {"stdout": stdout, "stderr": stderr, "exit_code": process.poll(),
                      "execution_state": "unknown" if timed_out or process.poll() is None else "completed", "truncated": truncated}
            with self.lock:
                self._refresh_tasks()
                result.update(task_id=task["task_id"], pid=process.pid, log_path=log_path, status=task["status"])
            if timed_out:
                result.update(timed_out=True, cleanup=cleanup, error="Command timed out; side effects may already have occurred")
            if incomplete:
                result["output_incomplete"] = True
            if state.get("log_incomplete"):
                result["log_incomplete"] = True
            return result
        except OSError as exc:
            return {"stdout": "", "stderr": "", "exit_code": None,
                    "task_id": task["task_id"] if task else None,
                    "execution_state": "not_started" if process is None else "unknown", "truncated": False, "error": str(exc)}
        finally:
            if task is not None:
                with self.lock:
                    task["in_request"] = False
            if process is not None:
                with self.lock:
                    if process.poll() is not None:
                        self.commands.pop(process.pid, None)
                # Do not block closing pipes while a bounded reader is inside read().
                if not any(t.is_alive() for t in readers):
                    for pipe in (process.stdout, process.stderr):
                        if pipe:
                            pipe.close()
                    if log:
                        log.close()
            if process is not None and any(t.is_alive() for t in readers):
                # A detached descendant may keep a pipe open. Keep its concurrency
                # slot reserved until both readers end, so repeated submissions can
                # never create an unbounded number of blocked drain threads.
                def reap_readers():
                    for reader in readers:
                        reader.join()
                    for pipe in (process.stdout, process.stderr):
                        if pipe:
                            pipe.close()
                    if log:
                        log.close()
                    self.command_slots.release()
                threading.Thread(target=reap_readers, daemon=True).start()
            else:
                if log:
                    log.close()
                self.command_slots.release()

    def run_script(self, script_path, args=None, working_dir=None, python_executable=None, env=None):
        script = checked_path(script_path, existing=True)
        if not os.path.isfile(script):
            raise BridgeError("script_path must be a regular file")
        if args is None:
            args = []
        if not isinstance(args, list) or any(not isinstance(arg, str) or "\x00" in arg for arg in args):
            raise BridgeError("args must be an argv list of strings without NUL")
        cwd = checked_path(os.path.dirname(script) if working_dir is None else working_dir, existing=True)
        interpreter = checked_path(sys.executable if python_executable is None else python_executable, existing=True)
        if not os.path.isdir(cwd) or not os.path.isfile(interpreter):
            raise BridgeError("working_dir must be a directory and python_executable a regular file")
        child_env = child_environment(env)
        return self._start_background([interpreter, "-u", script, *args], cwd, child_env,
                                      "script", script_path=script)

    def start_task(self, program, args=None, working_dir=None, env=None):
        program = checked_path(program, existing=True)
        if not os.path.isfile(program):
            raise BridgeError("program must be a regular executable file")
        if args is None:
            args = []
        if not isinstance(args, list) or any(not isinstance(arg, str) or "\x00" in arg for arg in args):
            raise BridgeError("args must be an argv list of strings without NUL")
        cwd = checked_path(self.workspace if working_dir is None else working_dir, existing=True)
        if not os.path.isdir(cwd):
            raise BridgeError("working_dir must be a directory")
        return self._start_background([program, *args], cwd, child_environment(env), "task", program=program)

    def _start_background(self, argv, cwd, child_env, kind, **extra):
        with self.lock:
            if self.closed:
                raise BridgeError("Worker is shutting down", 503)
            if hasattr(self, '_assert_request_active'):
                self._assert_request_active()
            self._refresh_tasks()
            if sum(bool(p["members"]) or not p["membership_verified"] for p in self.scripts.values()) >= 32:
                raise BridgeError("Background task concurrency limit reached", 429)
            log_path = checked_path(os.path.join(self.state_dir, f"{kind}-{uuid.uuid4().hex}.log"))
            with open(log_path, "xb") as log:
                process, job = spawn_task(argv, cwd=cwd, env=child_env,
                                          stdout=log, stderr=subprocess.STDOUT)
            task = self._register_task(process, job, kind, log_path, **extra)
            self.scripts[process.pid] = task
            return {"task_id": task["task_id"], "pid": process.pid, "log_path": log_path, "status": "running"}

    def fs_mkdir(self, path):
        path = checked_path(path)
        with self.mutation_commit():
            os.makedirs(path, exist_ok=True)
        checked_path(path, existing=True)
        return {"ok": True, "path": path}

    def mkdir(self, dir_path):
        return self.fs_mkdir(dir_path)

    def fs_stat(self, path, hash=False):
        if not isinstance(hash, bool):
            raise BridgeError("hash must be boolean")
        path = checked_path(path)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return {"exists": False}
        result = {"exists": True, "type": "dir" if stat.S_ISDIR(info.st_mode) else "file", "size": info.st_size,
                  "mtime_ns": info.st_mtime_ns, "file_identity": [info.st_dev, info.st_ino]}
        if stat.S_ISREG(info.st_mode):
            result["stream_protocol"] = 1
        if hash and result["type"] == "file":
            result["sha256"] = sha256_file(path)
        return result

    def fs_list(self, path):
        path = checked_path(path, existing=True)
        if not os.path.isdir(path):
            raise BridgeError("Path is not a directory")
        entries = []
        with os.scandir(path) as iterator:
            for entry in iterator:
                checked_path(entry.path, existing=True)
                info = entry.stat(follow_symlinks=False)
                entries.append({"name": entry.name, "path": entry.path, "type": "dir" if entry.is_dir(follow_symlinks=False) else "file", "size": info.st_size})
                if len(entries) > 50000:
                    raise BridgeError("Directory exceeds listing limit", 413)
        entries.sort(key=lambda entry: entry["name"].casefold())
        return {"entries": entries}

    def list_dir(self, dir_path=None):
        path = checked_path(self.workspace if dir_path is None else dir_path, existing=True)
        result = self.fs_list(path)
        result["directory"] = path
        return result

    def fs_read(self, path, offset, length):
        path = checked_path(path, existing=True)
        integer(offset, "offset")
        integer(length, "length", 1, MAX_CHUNK)
        if not os.path.isfile(path):
            raise BridgeError("Path is not a regular file")
        with open(path, "rb") as stream:
            stream.seek(offset)
            data = stream.read(length)
        return {"data": base64.b64encode(data).decode("ascii"), "bytes": len(data)}

    def fs_write_many(self, entries, verify=True):
        return transfer_bulk.write_many(self, entries, verify, checked_path=checked_path)

    def fs_read_many(self, paths, verify=True):
        return transfer_bulk.read_many(self, paths, verify, checked_path=checked_path)

    def fs_open_write(self, path, verify=True):
        if not isinstance(verify, bool):
            raise BridgeError("verify must be boolean")
        path = checked_path(path)
        if os.path.isdir(path):
            raise BridgeError("Destination is a directory")
        checked_path(os.path.dirname(path), existing=True)
        with self.lock:
            if self.closed:
                raise BridgeError("Worker is shutting down", 503)
            if hasattr(self, '_assert_request_active'):
                self._assert_request_active()
            if len(self.transfers) >= MAX_TRANSFERS:
                raise BridgeError("Transfer limit reached", 429)
            transfer_id = uuid.uuid4().hex
            temp_path = checked_path(os.path.join(os.path.dirname(path), f".windows-bridge-{transfer_id}.tmp"))
            # x+b is exclusive and keeps our exact handle open through publication.
            stream = open(temp_path, "x+b")
            self.transfers[transfer_id] = {"path": path, "temp_path": temp_path, "stream": stream,
                                           "size": 0, "verify": verify, "digest": None, "checksum_mode": "legacy",
                                           "identity": os.fstat(stream.fileno()), "lock": threading.RLock()}
            return {"transfer_id": transfer_id, "temp_path": temp_path, "stream_protocol": 1}

    def _legacy_checksum(self, transfer):
        if transfer["verify"] and transfer["checksum_mode"] == "legacy" and transfer["digest"] is None:
            transfer["digest"] = hashlib.sha256()

    def _endpoint_checksum(self, transfer):
        # Private negotiation, performed before receipt. Commit then requires the
        # independent source checksum and hashes the staged disk exactly once.
        if not transfer["verify"] or transfer["size"] != 0 or transfer["digest"] is not None:
            raise BridgeError("Endpoint checksum requires an empty verified transfer", 409)
        transfer["checksum_mode"] = "endpoint"

    def _transfer(self, transfer_id):
        if not isinstance(transfer_id, str):
            raise BridgeError("Invalid transfer_id")
        with self.lock:
            transfer = self.transfers.get(transfer_id)
        if transfer is None:
            raise BridgeError("Unknown transfer_id", 404)
        return transfer

    def _owned_temp(self, transfer):
        path = checked_path(transfer["temp_path"], existing=True)
        info = os.stat(path, follow_symlinks=False)
        expected = transfer["identity"]
        if (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
            raise BridgeError("Owned temporary file identity changed", 409)
        return path

    def fs_write_chunk(self, transfer_id, offset, data):
        integer(offset, "offset")
        if not isinstance(data, str) or len(data) > ((MAX_CHUNK + 2) // 3) * 4:
            raise BridgeError("Chunk exceeds 1 MiB", 413)
        try:
            chunk = base64.b64decode(data, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise BridgeError("Invalid base64 data") from exc
        if len(chunk) > MAX_CHUNK:
            raise BridgeError("Chunk must contain at most 1048576 bytes")
        transfer = self._transfer(transfer_id)
        with transfer["lock"]:
            if transfer.get('streaming'):
                raise BridgeError('Transfer has an active streaming upload',409)
            if transfer["stream"].closed:
                raise BridgeError("Transfer is closed", 409)
            self._owned_temp(transfer)
            if offset != transfer["size"]:
                raise BridgeError("Chunk offset is not sequential", 409)
            with self.mutation_commit():
                self._legacy_checksum(transfer)
                transfer["stream"].write(chunk)
                if transfer["digest"] is not None:
                    transfer["digest"].update(chunk)
                transfer["size"] += len(chunk)
            return {"bytes": len(chunk), "offset": transfer["size"]}

    def fs_commit(self, transfer_id, expected_size, sha256=None, verify=True):
        integer(expected_size, "expected_size")
        if not isinstance(verify, bool):
            raise BridgeError("verify must be boolean")
        if sha256 is not None and (not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256)):
            raise BridgeError("Invalid SHA-256")
        transfer = self._transfer(transfer_id)
        with transfer["lock"]:
            if transfer.get('streaming'):
                raise BridgeError('Transfer has an active streaming upload',409)
            if verify != transfer["verify"]:
                raise BridgeError("verify must match fs_open_write", 409)
            if not verify and sha256 is not None:
                raise BridgeError("sha256 requires verify=true")
            endpoint = transfer["checksum_mode"] == "endpoint"
            if endpoint and sha256 is None:
                raise BridgeError("Endpoint checksum requires source SHA-256", 409)
            stream = transfer["stream"]
            if stream.closed:
                raise BridgeError("Transfer is closed", 409)
            stream.flush()
            os.fsync(stream.fileno())
            temp_path = self._owned_temp(transfer)
            actual = None
            if verify:
                self._legacy_checksum(transfer)
                digest = None if endpoint else transfer["digest"].hexdigest()
                # Rehash from disk: shared handles or external writes must not bypass integrity.
                stream.seek(0)
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            size = os.fstat(stream.fileno()).st_size
            if (size != expected_size or size != transfer["size"] or
                    (verify and ((not endpoint and actual != digest) or
                                 (sha256 is not None and not hmac.compare_digest(actual, sha256.lower()))))):
                raise BridgeError("Transfer integrity check failed; destination preserved", 409)
            destination = checked_path(transfer["path"])
            if os.path.isdir(destination):
                raise BridgeError("Destination is a directory", 409)
            with self.mutation_commit():
                # Windows requires the ordinary Python handle closed before replace.
                stream.close()
                self._owned_temp(transfer)
                checked_path(destination)
                os.replace(temp_path, destination)
                with self.lock:
                    self.transfers.pop(transfer_id, None)
            return {"size": size, "sha256": actual, "publication_state": "published"}

    def fs_abort(self, transfer_id):
        transfer = self._transfer(transfer_id)
        with transfer["lock"], self.mutation_commit():
            if transfer.get('streaming') and not getattr(getattr(self,'context',None),'local_admin',False):
                raise BridgeError('Transfer has an active streaming upload',409)
            transfer["stream"].close()
            try:
                temp = self._owned_temp(transfer)
                os.unlink(temp)
            except FileNotFoundError:
                pass
            except BridgeError:
                # Never delete a replaced file or follow a newly installed reparse point.
                raise
            with self.lock:
                self.transfers.pop(transfer_id, None)
        return {"ok": True}

    def _task(self, task_id):
        if not isinstance(task_id, str) or not task_id:
            raise BridgeError("task_id must be a nonempty string")
        task = self.tasks.get(task_id)
        if task is None:
            raise BridgeError("Unknown task_id", 404)
        return task

    def read_log(self, task_id=None, lines=50, *, log_path=None):
        # Legacy file reads require the explicit internal log_path parameter.
        # A task_id always identifies a tracked task, even if it resembles a path.
        if log_path is not None and task_id is not None:
            raise BridgeError("Specify task_id or log_path, not both")
        with self.lock:
            self._refresh_tasks()
            if log_path is None:
                log_path = self._task(task_id)["log_path"]
        path = checked_path(log_path, existing=True)
        integer(lines, "lines", 0, 10000)
        if not os.path.isfile(path):
            raise BridgeError("log_path must be a regular file")
        with open(path, "rb") as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - MAX_OUTPUT))
            data = stream.read(MAX_OUTPUT)
        content = data.decode("utf-8", "replace").splitlines(keepends=True)
        status = "untracked"
        exit_code = None
        task_id = None
        with self.lock:
            self._refresh_tasks()
            for tracked in self.tasks.values():
                if ntpath.normcase(tracked["log_path"]) == ntpath.normcase(path):
                    exit_code = tracked["process"].poll()
                    status = tracked["status"]
                    task_id = tracked["task_id"]
                    break
        return {"log_path": path, "stdout": "".join(content[-lines:]) if lines else "", "status": status,
                "task_id": task_id, "exit_code": exit_code, "truncated": size > MAX_OUTPUT or len(content) > lines}

    def stop_task(self, task_id):
        with self.lock:
            return self._cancel_task(self._task(task_id))

    def kill_process(self, pid=None, task_id=None):
        if pid is None and task_id is None:
            raise BridgeError("pid or task_id is required")
        if pid is not None:
            integer(pid, "pid", 1, 0xFFFFFFFF)
        if task_id is not None:
            if not isinstance(task_id, str):
                raise BridgeError("task_id must be a string")
            with self.lock:
                task = self.tasks.get(task_id)
                if task is None:
                    raise BridgeError("Unknown task_id", 404)
                if pid is not None and pid != task["pid"]:
                    raise BridgeError("pid does not match task_id")
                return self._cancel_task(task)
        # Preserve unrestricted explicit PID requests, including non-bridge tasks.
        # A known root PID can use the stronger handle-backed whole-task cleanup.
        with self.lock:
            self._refresh_tasks()
            for task in self.tasks.values():
                if task["pid"] == pid and pid in task["members"]:
                    return self._cancel_task(task)
        if not pid_alive(pid):
            return {"pid": pid, "terminated": False, "status": "not_running"}
        try:
            result = terminate_tree(pid)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"pid": pid, "terminated": False, "status": "unknown", "error": str(exc)}
        result.update(pid=pid, status="terminated" if result["terminated"] else "failed")
        return result

    def check_status(self, task_id=None, details=False):
        if not isinstance(details, bool):
            raise BridgeError("details must be boolean")
        if task_id is not None:
            with self.lock:
                self._refresh_tasks()
                return self._task_summary(self._task(task_id), details)
        result = {"platform": "windows", "python": sys.version.split()[0], "pid": os.getpid(), "worker_pid": os.getpid(),
                  "disk": dict(zip(("total", "used", "free"), shutil.disk_usage(self.workspace)))}
        try:
            result.update(system_status())
        except OSError as exc:
            result["status_error"] = str(exc)
        with self.lock:
            self._refresh_tasks()
            bridge_members = None
            result["job_membership_verified"] = False
            try:
                bridge_members = current_job_members()
                result["job_membership_verified"] = True
            except OSError:
                pass  # Direct local tests may run without a launcher job.
            active = [t for t in self.tasks.values() if t["status"] in ("running", "unknown")]
            terminal = sorted((t for t in self.tasks.values() if t["status"] not in ("running", "unknown")),
                              key=lambda t: t.get("finished_at", t["started_at"]), reverse=True)[:5]
            result["tasks"] = [self._task_summary(t, details, bridge_members) for t in active + terminal]
            result["open_transfers"] = len(self.transfers)
        return result

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            tasks = list(self.tasks.values())
            transfers = list(self.transfers)
        for task in tasks:
            with self.lock:
                try:
                    self._cancel_task(task)
                except (OSError, subprocess.TimeoutExpired):
                    pass  # Launcher Job Object supplies the final lifetime boundary.
                finally:
                    task["job"].close()
        for transfer_id in transfers:
            try:
                self.fs_abort(transfer_id)
            except (BridgeError, OSError):
                pass  # Do not delete a temp whose ownership can no longer be proven.


class BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, port, token, worker):
        if not isinstance(token, str) or len(token) < 32 or any(c in token for c in "\r\n"):
            raise BridgeError("Config token must contain at least 32 characters and no newline")
        self.token = token
        self.worker = worker
        self.request_slots = threading.BoundedSemaphore(24)
        super().__init__(("127.0.0.1", integer(port, "port", 0, 65535)), Handler)

    def process_request(self, request, client_address):
        if not self.request_slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.request_slots.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "WindowsBridge/1"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, format, *args):
        pass  # Request paths, headers and payloads may contain secrets.

    def respond(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(data) > MAX_BODY:
            status, data = 413, b'{"error":"Response exceeds 8 MiB"}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        values = self.headers.get_all("Authorization", [])
        if len(values) != 1 or not hmac.compare_digest(values[0], "Bearer " + self.server.token):
            self.respond(401, {"error": "Unauthorized"})
            return False
        return True

    def do_GET(self):
        if not self.authorized():
            return
        if self.path != "/health":
            self.respond(404, {"error": "Unknown endpoint"})
            return
        self.respond(200, {"ok": True, "protocol": 1, "platform": "windows", "pid": os.getpid()})

    def do_POST(self):
        if not self.authorized():
            return
        if worker_stream.handle(self, checked_path=checked_path, error_type=BridgeError, max_metadata=MAX_BODY):
            return
        if self.path != "/rpc":
            self.respond(404, {"error": "Unknown endpoint"})
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]) or self.headers.get("Transfer-Encoding"):
                raise BridgeError("One Content-Length is required; chunked requests are unsupported")
            size = int(lengths[0])
            if size > MAX_BODY:
                raise BridgeError("Request exceeds 8 MiB", 413)
            body = self.rfile.read(size)
            if len(body) != size:
                raise BridgeError("Incomplete request body")
            request = json.loads(body.decode("utf-8"), parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Invalid numeric constant")))
            if not isinstance(request, dict) or not isinstance(request.get("method"), str):
                raise BridgeError("Expected method and params JSON object")
            self.respond(200, self.server.worker.rpc(request["method"], request.get("params", {})))
        except BridgeError as exc:
            self.respond(exc.status, {"error": str(exc)})
        except (ValueError, UnicodeError) as exc:
            self.respond(400, {"error": "Invalid JSON or parameter: " + str(exc)[:300]})
        except OSError as exc:
            self.respond(400, {"error": str(exc)[:1000]})
        except Exception:
            self.respond(500, {"error": "Internal worker error"})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    config_path = checked_path(args.config, existing=True)
    with open(config_path, "r", encoding="utf-8-sig") as stream:
        config = json.load(stream)
    worker = Worker(config)
    server = BridgeHTTPServer(config["port"], config["token"], worker)
    atexit.register(worker.close)
    def stop(signum, frame):
        # shutdown() must run outside the serve_forever thread.
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        worker.close()


if __name__ == "__main__":
    main()
