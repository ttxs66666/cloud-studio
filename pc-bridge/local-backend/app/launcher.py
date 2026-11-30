"""Console supervisor for the private, temporary Windows bridge (stdlib only)."""
from __future__ import annotations

import argparse
import ctypes
import importlib.util
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.request

from channel_state import read_status, StatusPublisher, report_failure

LOG_LIMIT = 2 * 1024 * 1024
CREATE_SUSPENDED = 0x00000004
LEASE_INTERVAL = 5
HEALTH_INTERVAL = 60
HEALTH_FAILURE_LIMIT = 3

# Executed as the SSH session's direct child. A pidfd pins that exact parent,
# preventing PID reuse from ever redirecting the cleanup signal to a new process.
# No server settings, other sessions, or listening sockets are modified.
REMOTE_LEASE_SCRIPT = r'''
import os, select, signal, time

def main():
    parent = os.getppid()
    handle = None
    def identity():
        if parent <= 1 or os.getppid() != parent:
            raise ValueError("parent changed")
        executable = os.readlink("/proc/%d/exe" % parent).rsplit("/", 1)[-1]
        if executable not in ("sshd", "sshd-session"):
            raise ValueError("not an SSH session")
        if os.stat("/proc/%d" % parent).st_uid != os.getuid():
            raise ValueError("different owner")
        with open("/proc/%d/stat" % parent, encoding="ascii") as stream:
            fields = stream.read().rsplit(")", 1)[1].split()
        return executable, fields[19]
    try:
        handle = os.pidfd_open(parent, 0)
        original = identity()
        signal.pidfd_send_signal(handle, 0)
        deadline = time.monotonic() + 30
        print("Remote tunnel lease ready.", flush=True)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            readable, _, _ = select.select([0], [], [], remaining)
            if not readable:
                break
            data = os.read(0, 1024)
            if not data:
                break
            deadline = time.monotonic() + 30
        if identity() == original:
            signal.pidfd_send_signal(handle, signal.SIGTERM)
        return 0
    except (OSError, ValueError, AttributeError, IndexError):
        print("Remote tunnel lease unavailable; refusing unsafe cleanup.", flush=True)
        return 2
    finally:
        if handle is not None:
            os.close(handle)

if __name__ == "__main__":
    raise SystemExit(main())
'''


def lease_command():
    # exec prevents an intermediate shell from becoming the watchdog's parent.
    return "exec python3 -u -c " + shlex.quote(REMOTE_LEASE_SCRIPT)


def pump_lease(child):
    """A tiny bounded heartbeat stream; a dead SSH pipe ends this thread."""
    try:
        while child.poll() is None:
            child.stdin.write(b"lease\n")
            child.stdin.flush()
            time.sleep(LEASE_INTERVAL)
    except (OSError, ValueError):
        pass
    finally:
        try:
            child.stdin.close()
        except (OSError, ValueError):
            pass


class AlreadyRunning(RuntimeError):
    pass


class Singleton:
    """OS-held byte lock, automatically released even after abnormal exit."""
    def __init__(self, path):
        self.path = Path(path)
        self.file = None

    def __enter__(self):
        self.file = self.path.open("a+b")
        self.file.seek(0, 2)
        if not self.file.tell():
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            self.file = None
            raise AlreadyRunning("The bridge launcher is already running.") from exc
        return self

    def __exit__(self, *args):
        if self.file:
            self.file.close()


class WindowsJob:
    """All children must enter this kill-on-close job before executing user code."""
    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("The bridge launcher requires Windows Job Objects.")
        from ctypes import wintypes as w
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        k = self.k
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
        k.CreateJobObjectW.restype = w.HANDLE
        k.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        k.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        k.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        k.CloseHandle.argtypes = [w.HANDLE]
        k.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
        k.CreateToolhelp32Snapshot.restype = w.HANDLE
        k.OpenThread.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        k.OpenThread.restype = w.HANDLE
        k.ResumeThread.argtypes = [w.HANDLE]
        k.ResumeThread.restype = w.DWORD

        class Basic(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", w.DWORD), ("min_ws", ctypes.c_size_t),
                        ("max_ws", ctypes.c_size_t), ("active", w.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", w.DWORD),
                        ("scheduling", w.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", ctypes.c_ulonglong * 6),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]

        self.handle = k.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = Extended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            err = ctypes.WinError(ctypes.get_last_error())
            k.CloseHandle(self.handle)
            self.handle = None
            raise err

    def assign_and_resume(self, child):
        from ctypes import wintypes as w
        if not self.k.AssignProcessToJobObject(self.handle, int(child._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

        class ThreadEntry(ctypes.Structure):
            _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("tid", w.DWORD),
                        ("pid", w.DWORD), ("base", w.LONG), ("delta", w.LONG),
                        ("flags", w.DWORD)]

        self.k.Thread32First.argtypes = [w.HANDLE, ctypes.POINTER(ThreadEntry)]
        self.k.Thread32Next.argtypes = [w.HANDLE, ctypes.POINTER(ThreadEntry)]
        snapshot = self.k.CreateToolhelp32Snapshot(4, 0)
        if snapshot == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = ThreadEntry()
            entry.size = ctypes.sizeof(entry)
            found = self.k.Thread32First(snapshot, ctypes.byref(entry))
            while found:
                if entry.pid == child.pid:
                    thread = self.k.OpenThread(2, False, entry.tid)
                    if not thread:
                        raise ctypes.WinError(ctypes.get_last_error())
                    try:
                        if self.k.ResumeThread(thread) == 0xFFFFFFFF:
                            raise ctypes.WinError(ctypes.get_last_error())
                    finally:
                        self.k.CloseHandle(thread)
                    return
                found = self.k.Thread32Next(snapshot, ctypes.byref(entry))
            raise RuntimeError("Cannot locate the suspended child's primary thread.")
        finally:
            self.k.CloseHandle(snapshot)

    def close(self):
        if self.handle:
            self.k.TerminateJobObject(self.handle, 1)
            self.k.CloseHandle(self.handle)
            self.handle = None


def pump_log(stream, path):
    """Continuously drain output, retaining at most two LOG_LIMIT files."""
    try:
        output = Path(path).open("ab", buffering=0)
        try:
            while True:
                data = stream.read1(8192) if hasattr(stream, "read1") else stream.read(8192)
                if not data:
                    break
                if output.tell() + len(data) > LOG_LIMIT:
                    output.close()
                    Path(path).replace(str(path) + ".1")
                    output = Path(path).open("wb", buffering=0)
                output.write(data)
        finally:
            output.close()
    except OSError:
        # Keep draining even if disk writes fail, so children cannot deadlock.
        while stream.read(8192):
            pass
    finally:
        stream.close()


class Children:
    def __init__(self, job):
        self.job = job
        self.children = []
        self.threads = []

    def spawn(self, command, log=None, capture=False, lease=False):
        child = subprocess.Popen(command, stdin=subprocess.PIPE if lease else subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 creationflags=CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW,
                                 close_fds=True)
        # Track immediately, including a suspended child that failed assignment.
        self.children.append(child)
        try:
            self.job.assign_and_resume(child)
        except BaseException:
            if not reap_child(self, child):
                raise RuntimeError("Failed suspended child remains tracked for final cleanup.") from None
            raise
        if not capture:
            self.threads = [thread for thread in self.threads if thread.is_alive()]
            thread = threading.Thread(target=pump_log, args=(child.stdout, log), daemon=True)
            thread.start()
            child._channel_log_pump = thread
            self.threads.append(thread)
        if lease:
            thread = threading.Thread(target=pump_lease, args=(child,), daemon=True)
            thread.start()
            self.threads.append(thread)
        return child

    def close(self):
        try:
            self.job.close()
        except Exception as exc:
            report_failure("cleanup.job", exc)
        for child in list(self.children):
            reap_child(self, child)
        for thread in self.threads:
            thread.join(timeout=2)


def reap_child(children, child):
    """Forget only reaped children; a cleanup failure remains owned and tracked."""
    try:
        if child.poll() is None:
            try:
                child.kill()
            except OSError:
                # It may have exited between poll and kill; still try to reap.
                pass
        child.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        report_failure("cleanup.child", exc)
        return False
    if child in children.children:
        children.children.remove(child)
    for stream in (getattr(child, "stdout", None), getattr(child, "stdin", None)):
        if stream is getattr(child, "stdout", None):
            pump = getattr(child, "_channel_log_pump", None)
            if pump is not None and pump.is_alive():
                continue  # The drainer owns its stream until EOF.
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass
    return True


def load_config(path):
    path = Path(path).resolve()
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    for key in ("python_executable", "ssh_executable", "ssh_host", "ssh_user", "ssh_key",
                "ssh_known_hosts", "workspace", "state_dir", "vps_dir", "worker_config"):
        if not isinstance(config.get(key), str) or not config[key] or "\0" in config[key]:
            raise ValueError("Invalid configuration field: " + key)
    for key in ("ssh_port", "local_port", "remote_port"):
        if type(config.get(key)) is not int or not 1 <= config[key] <= 65535:
            raise ValueError("Invalid port: " + key)
    if config["ssh_host"].startswith("-") or any(ch.isspace() for ch in config["ssh_host"]):
        raise ValueError("Invalid SSH host.")
    for key in ("python_executable", "ssh_executable", "ssh_key", "ssh_known_hosts",
                "workspace", "state_dir", "worker_config"):
        if not Path(config[key]).is_absolute():
            raise ValueError("Configuration paths must be absolute: " + key)
    worker = json.loads(Path(config["worker_config"]).read_text(encoding="utf-8-sig"))
    if not isinstance(worker.get("token"), str) or not worker["token"]:
        raise ValueError("Worker token is missing.")
    if worker.get("port") != config["local_port"]:
        raise ValueError("Worker and launcher ports differ.")
    config["token"] = worker["token"]
    config["worker_script"] = str(path.parent / "worker.py")
    return config


def ssh_base(config):
    return [config["ssh_executable"], "-F", "NUL", "-p", str(config["ssh_port"]), "-l", config["ssh_user"],
            "-i", config["ssh_key"], "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + config["ssh_known_hosts"],
            "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=10",
            "-o", "ServerAliveCountMax=3", "-o", "ConnectTimeout=10"]


def tunnel_command(config):
    forward = "127.0.0.1:{remote_port}:127.0.0.1:{local_port}".format(**config)
    return ssh_base(config) + ["-T", "-R", forward, config["ssh_host"], lease_command()]


def remote_health_command(config):
    # The token is read on the VPS. No credential enters argv or shell text.
    script = ("import json,pathlib,urllib.request;"
              "t=pathlib.Path(" + repr(config["vps_dir"].rstrip("/") + "/bridge-token") + ").read_text().strip();"
              "r=urllib.request.Request('http://127.0.0.1:" + str(config["remote_port"]) +
              "/health',headers={'Authorization':'Bearer '+t});"
              "o=urllib.request.build_opener(urllib.request.ProxyHandler({}));"
              "d=json.loads(o.open(r,timeout=4).read(4096));"
              "assert d.get('ok') is True and d.get('protocol')==1 and d.get('platform')=='windows';"
              "print(json.dumps(d))")
    return ssh_base(config) + ["-T", config["ssh_host"], "python3 -c " + shlex.quote(script)]


def valid_health(data):
    return (isinstance(data, dict) and data.get("ok") is True and
            data.get("protocol") == 1 and data.get("platform") == "windows")


def probe_failure_reason(output):
    """Classify captured diagnostics without exposing commands or credentials."""
    data = output.lower() if isinstance(output, bytes) else b""
    for marker, reason in (
            (b"host key verification failed", "ssh_host_key_rejected"),
            (b"remote host identification has changed", "ssh_host_key_rejected"),
            (b"permission denied", "ssh_authentication_failed"),
            (b"timed out during banner exchange", "ssh_handshake_timeout"),
            (b"connection timed out", "ssh_connect_timeout"),
            (b"connection refused", "connection_refused"),
            (b"connection closed", "connection_closed"),
            (b"timed out", "check_timeout")):
        if marker in data:
            return reason
    return "remote_check_failed"


def report_probe_failure(stage, reason, started, child=None):
    # Only internal fixed labels and numeric metadata are emitted, never output.
    code = getattr(child, "returncode", None)
    code = str(code) if type(code) is int else "pending"
    print("%s probe=%s reason=%s exit=%s elapsed=%.1fs" % (
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), stage, reason,
        code, time.monotonic() - started), flush=True)


def report_disconnect(reason, child):
    code = child.poll() if child is not None else None
    code = str(code) if type(code) is int else "running"
    print("%s disconnect reason=%s ssh_exit=%s" % (
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), reason, code), flush=True)


def local_health(config):
    try:
        request = urllib.request.Request("http://127.0.0.1:%d/health" % config["local_port"],
                                         headers={"Authorization": "Bearer " + config["token"]})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=2) as response:
            return valid_health(json.loads(response.read(4096)))
    except Exception:
        return False


def remote_health(config, children):
    child = None
    started = time.monotonic()
    try:
        child = children.spawn(remote_health_command(config), capture=True)
        output, _ = child.communicate(timeout=15)
        if child.returncode != 0:
            report_probe_failure("remote_health", probe_failure_reason(output), started, child)
            return False
        # SSH output is bounded in normal operation (one health object). Parse only
        # the final line because first-use Windows SSH may emit harmless notices.
        healthy = valid_health(json.loads(output.splitlines()[-1]))
        if not healthy:
            report_probe_failure("remote_health", "invalid_health_response", started, child)
        return healthy
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError) as exc:
        reason = ("probe_timeout" if isinstance(exc, subprocess.TimeoutExpired) else
                  "local_probe_io_error" if isinstance(exc, OSError) else "invalid_health_response")
        report_probe_failure("remote_health", reason, started, child)
        return False
    finally:
        if child is not None:
            if not reap_child(children, child):
                # Continuing would accumulate live probes whose cleanup failed.
                # Stop this owner so its Job is closed before any panel recovery.
                raise RuntimeError("Health probe cleanup failed; channel owner must stop.") from None


class Supervisor:
    def __init__(self, config, children):
        self.config = config
        self.children = children
        self.state_dir = Path(config["state_dir"])
        self.stop_file = self.state_dir / "stop.request"
        self.stop = threading.Event()
        self.worker = None
        self.ssh = None
        self.started = time.time()
        self.state = {}
        self.publisher = StatusPublisher(self.state_dir / "status.json")
        self.failure_stage = None
        self.health_failures = 0
        self.last_disconnect_reason = None

    def status(self, state, error=None):
        self.state = {"launcher_pid": os.getpid(),
                      "worker_pid": self.worker.pid if self.worker and self.worker.poll() is None else None,
                      "ssh_pid": self.ssh.pid if self.ssh and self.ssh.poll() is None else None,
                      "state": state, "last_error": error,
                      "failure_stage": self.failure_stage,
                      "health_failures": self.health_failures,
                      "last_disconnect_reason": self.last_disconnect_reason,
                      "started_at": self.started, "updated_at": time.time(),
                      "local_port": self.config["local_port"], "remote_port": self.config["remote_port"]}
        return self.publisher.publish(self.state)

    def stopping(self):
        return self.stop.is_set() or self.stop_file.exists()

    def pause(self, seconds):
        deadline = time.monotonic() + seconds
        while not self.stopping() and time.monotonic() < deadline:
            self.stop.wait(min(0.25, max(0, deadline - time.monotonic())))

    def disconnect(self):
        if self.ssh and self.ssh.poll() is None:
            self.ssh.terminate()
            try:
                self.ssh.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.ssh.kill()
                self.ssh.wait(timeout=5)
        if self.ssh in self.children.children:
            self.children.children.remove(self.ssh)
        self.ssh = None

    def run(self):
        stage = "startup.stop_request"
        try:
            self.stop_file.unlink(missing_ok=True)
            self.status("starting")
            stage = "worker.spawn"
            self.worker = self.children.spawn([self.config["python_executable"],
                                               self.config["worker_script"], "--config",
                                               self.config["worker_config"]], self.state_dir / "worker.log")
            stage = "worker.startup_health"
            for _ in range(40):
                if self.stopping():
                    return 0
                if self.worker.poll() is not None:
                    raise RuntimeError("Worker exited during startup; see worker.log.")
                if local_health(self.config):
                    break
                self.pause(0.25)
            else:
                raise RuntimeError("Authenticated local worker health check failed.")
            backoff = 2
            while not self.stopping():
                if self.worker.poll() is not None:
                    raise RuntimeError("Worker exited; submitted jobs will be stopped.")
                self.health_failures = 0
                self.status("connecting")
                stage = "tunnel.spawn"
                self.ssh = self.children.spawn(tunnel_command(self.config), self.state_dir / "ssh.log", lease=True)
                stage = "tunnel.startup_health"
                self.pause(1)
                healthy = False
                reason = "startup_health_failed"
                for _ in range(3):
                    if self.stopping() or self.ssh.poll() is not None:
                        break
                    if local_health(self.config) and remote_health(self.config, self.children):
                        healthy = True
                        break
                    self.pause(1)
                if healthy and self.ssh.poll() is None:
                    self.status("connected")
                    print("Bridge connected. Keep this window open. Close it to stop all bridge jobs.", flush=True)
                    backoff = 2
                    stage = "tunnel.health"
                    while not self.stopping() and self.ssh.poll() is None:
                        self.pause(HEALTH_INTERVAL)
                        if self.stopping():
                            break
                        if self.ssh.poll() is not None:
                            break
                        if self.worker.poll() is not None:
                            raise RuntimeError("Worker exited; submitted jobs will be stopped.")
                        local_ok = local_health(self.config)
                        health_ok = local_ok and remote_health(self.config, self.children)
                        if self.stopping() or self.ssh.poll() is not None:
                            break
                        if not health_ok:
                            self.health_failures += 1
                            reason = "remote_health_failed" if local_ok else "local_worker_health_failed"
                            if self.health_failures >= HEALTH_FAILURE_LIMIT:
                                break
                            self.status("checking", reason)
                            print("Health check failed (%d/%d; %s). Keeping the running SSH connection; rechecking in %d seconds." % (
                                self.health_failures, HEALTH_FAILURE_LIMIT, reason, HEALTH_INTERVAL), flush=True)
                            continue
                        if self.health_failures:
                            print("Health check recovered; the existing SSH connection was preserved.", flush=True)
                        self.health_failures = 0
                        self.status("connected")
                if not self.stopping():
                    if self.ssh.poll() is not None:
                        reason = "main_ssh_exited"
                    self.last_disconnect_reason = reason
                    report_disconnect(reason, self.ssh)
                stage = "tunnel.disconnect"
                self.disconnect()
                if not self.stopping():
                    self.status("reconnecting", self.last_disconnect_reason)
                    print("Bridge disconnected. Retrying in %d seconds." % backoff, flush=True)
                    self.pause(backoff)
                    backoff = min(30, backoff * 2)
            return 0
        except Exception as exc:
            # Do not place raw exception/command text into a public status file.
            self.failure_stage = stage
            report_failure(stage, exc)
            self.status("error", "Launcher failure (%s); review local logs." % type(exc).__name__)
            print("Bridge stopped because a local component failed (%s)." % type(exc).__name__, flush=True)
            return 1
        finally:
            prior_error = self.state.get("last_error") if self.state.get("state") == "error" else None
            try:
                self.children.close()
            finally:
                self.ssh = None
                self.worker = None
                self.status("error" if prior_error else "stopped", prior_error)
                try:
                    self.stop_file.unlink(missing_ok=True)
                except OSError as exc:
                    report_failure("cleanup.stop_request", exc)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=str(Path(__file__).with_name("launcher.json")))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--stop", action="store_true")
    group.add_argument("--status", action="store_true")
    args = parser.parse_args(argv)
    stage = "startup.config"
    try:
        config = load_config(args.config)
        state_dir = Path(config["state_dir"])
        state_dir.mkdir(parents=True, exist_ok=True)
        if args.status:
            status = state_dir / "status.json"
            data = read_status(status)
            try:
                with Singleton(state_dir / "launcher.lock"):
                    data["launcher_running"] = False
                    if data["state"] not in ("stopped", "error", "not_started"):
                        data.update(state="stopped", worker_pid=None, ssh_pid=None,
                                    last_error="Launcher has exited; previous status was stale.")
            except AlreadyRunning:
                data["launcher_running"] = True
            print(json.dumps(data, indent=2))
            return 0
        if args.stop:
            # A lock probe prevents leaving a stale stop request when not running.
            try:
                with Singleton(state_dir / "launcher.lock"):
                    print("Bridge is not running.")
            except AlreadyRunning:
                (state_dir / "stop.request").write_text("stop\n", encoding="ascii")
                print("Stop requested. Bridge jobs will be terminated.")
            return 0
        with Singleton(state_dir / "launcher.lock"):
            stage = "startup.job"
            children = Children(WindowsJob())
            supervisor = Supervisor(config, children)
            for signum in (signal.SIGINT, signal.SIGTERM):
                signal.signal(signum, lambda *unused: supervisor.stop.set())
            return supervisor.run()
    except AlreadyRunning as exc:
        print(str(exc))
        return 0
    except Exception as exc:
        report_failure(stage, exc)
        print("Cannot start bridge (%s). Check launcher configuration and Windows Job support." % type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
