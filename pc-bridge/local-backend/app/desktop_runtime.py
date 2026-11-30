"""Opt-in, serialized adapter for Orca's unmodified Windows NDJSON helper.

No command strings are evaluated here. Element arguments are the helper's own
records from this session's latest snapshot, not guessed element identifiers.
"""
from __future__ import annotations

import base64
import copy
import json
import os
from pathlib import Path
import queue
import struct
import subprocess
import threading
import time
import uuid
import zlib


OBSERVE = {"handshake", "list_apps", "list_windows", "get_app_state"}
MUTATE = {"launch_app", "click", "perform_secondary_action", "scroll", "drag",
          "type_text", "press_key", "hotkey", "paste_text", "set_value"}
_SCREEN = {"noScreenshot", "screenshotFormat", "screenshotScale", "screenshotMaxEdge"}
_TARGET = {"app", "windowId", "windowIndex", "restoreWindow"}
_FIELDS = {
    "handshake": set(), "list_apps": set(), "list_windows": {"app"},
    "launch_app": {"app", "activate"},
    "get_app_state": _TARGET | _SCREEN | {"root"},
    "click": {"element", "x", "y", "click_count", "mouse_button", "modifiers"},
    "perform_secondary_action": {"element", "action"},
    "scroll": {"element", "x", "y", "direction", "pages"},
    "drag": {"fromElement", "toElement", "from_x", "from_y", "to_x", "to_y"},
    "type_text": {"element", "text"}, "press_key": {"key"},
    "hotkey": {"key"}, "paste_text": {"text"}, "set_value": {"element", "value"},
}
for _name in MUTATE - {"launch_app"}:
    _FIELDS[_name] |= _TARGET | _SCREEN | {"windowBounds"}
_EOF = object()
_MAX_LINE = 24 * 1024 * 1024
_MAX_IMAGE = 12 * 1024 * 1024


class _Failure(Exception):
    def __init__(self, code, message, unknown=False):
        self.code, self.message, self.unknown = code, message, unknown


class DesktopRuntime:
    """Starts disabled. Public methods return JSON-safe dictionaries.

    ``call`` accepts official helper operations plus a wrapper ``snapshotId``.
    A timeout after submission is unknown and is never retried. ``set_enabled``
    can interrupt an in-flight request without waiting for the serialization lock.
    Only the helper process is killed; application processes are never killed.
    """
    LEASE_SECONDS = 60.0

    def __init__(self, helper_path, state_dir):
        self.helper_path = Path(helper_path).absolute()
        self.state_dir = Path(state_dir).absolute()
        self._enabled = False
        self._closed = False
        self._guard = threading.RLock()
        self._serial = threading.Lock()
        self._process = None
        self._responses = None
        self._generation = 0
        self._counter = 0
        self._owner = None
        self._lease_until = 0.0
        self._snapshots = {}
        self._request_timeout = 30.0
        self._startup_timeout = 45.0

    @property
    def enabled(self):
        with self._guard:
            return self._enabled and not self._closed

    def _clock(self):
        return time.monotonic()

    @staticmethod
    def _error(code, message, unknown=False):
        return {"ok": False, "error": message, "error_code": code,
                "execution_state": "unknown" if unknown else "not_started"}

    def _expire(self):
        if self._owner is not None and self._clock() >= self._lease_until:
            self._owner = None
            self._lease_until = 0.0

    def _detach(self):
        """Guard held; also fences every reader using the old process."""
        process = self._process
        self._process = None
        self._responses = None
        self._generation += 1
        self._snapshots.clear()
        self._owner = None
        self._lease_until = 0.0
        return process

    @staticmethod
    def _kill(process):
        if process is None:
            return
        try:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            pass
        # Reader threads own stdout/stderr until EOF. Never print stderr.
        try:
            process.stdin.close()
        except (OSError, ValueError, AttributeError):
            pass

    def set_enabled(self, enabled):
        if type(enabled) is not bool:
            return self._error("invalid_argument", "enabled must be a boolean")
        with self._guard:
            if self._closed:
                return self._error("closed", "Desktop runtime is closed")
            self._enabled = enabled
            process = self._detach() if not enabled else None
        self._kill(process)
        return {"ok": True, "enabled": enabled}

    def release(self, session_id):
        with self._guard:
            self._expire()
            owned = self._owner == session_id
            if owned:
                process = self._detach()
            else:
                process = None
            self._snapshots.pop(session_id, None)
        self._kill(process)
        return {"ok": True, "released": owned}

    def revoke(self):
        """Fence queued and in-flight helper requests without changing local opt-in."""
        with self._guard:
            process = self._detach()
        self._kill(process)

    def close(self):
        with self._guard:
            self._enabled = False
            self._closed = True
            process = self._detach()
        self._kill(process)

    @staticmethod
    def _read_stdout(stream, responses):
        try:
            while True:
                line = stream.readline(_MAX_LINE + 1)
                if not line:
                    break
                if len(line) > _MAX_LINE or not line.endswith("\n"):
                    break
                try:
                    value = json.loads(line)
                except (ValueError, TypeError):
                    break
                if not isinstance(value, dict):
                    break
                responses.put_nowait(value)
        except (OSError, UnicodeError, ValueError, queue.Full):
            pass
        finally:
            try:
                responses.put_nowait(_EOF)
            except queue.Full:
                pass
            try:
                stream.close()
            except OSError:
                pass

    @staticmethod
    def _discard_stderr(stream):
        # Drain without storing, logging, or returning potentially sensitive text.
        try:
            while stream.read(4096):
                pass
        except (OSError, UnicodeError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _wait(self, responses, generation, timeout, submitted=False):
        deadline = self._clock() + timeout
        while True:
            with self._guard:
                if generation != self._generation or not self._enabled or self._closed:
                    raise _Failure("disabled", "Desktop access was disabled; inspect before retrying", submitted)
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise _Failure("timeout", "Desktop helper timed out; no automatic retry", submitted)
            try:
                value = responses.get(timeout=min(remaining, 0.1))
            except queue.Empty:
                continue
            if value is _EOF:
                raise _Failure("helper_exited", "Desktop helper ended; no automatic retry", submitted)
            return value

    def _ensure_started(self, authorization=None):
        with self._guard:
            if authorization is not None:
                authorization()
            if self._process is not None and self._process.poll() is None:
                return self._process, self._responses, self._generation
            if self._process is not None:
                self._detach()
                raise _Failure("helper_exited", "Desktop helper ended; take a fresh snapshot before acting")
            if not self.helper_path.is_file():
                raise _Failure("helper_missing", "Official desktop helper is missing")
            responses = queue.Queue(maxsize=4)
            command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                       "-File", str(self.helper_path), "-Serve"]
            try:
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                           errors="strict", bufsize=1,
                                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except OSError:
                raise _Failure("helper_start_failed", "Desktop helper could not start") from None
            self._process, self._responses = process, responses
            generation = self._generation
        threading.Thread(target=self._read_stdout, args=(process.stdout, responses), daemon=True).start()
        threading.Thread(target=self._discard_stderr, args=(process.stderr,), daemon=True).start()
        ready = self._wait(responses, generation, self._startup_timeout)
        if ready != {"ready": True}:
            raise _Failure("protocol_error", "Desktop helper readiness message was invalid")
        return process, responses, generation

    def _validate(self, operation, session_id):
        if not isinstance(session_id, str) or not session_id or len(session_id) > 256 or "\0" in session_id:
            raise _Failure("invalid_argument", "session_id must be a nonempty string")
        if not isinstance(operation, dict):
            raise _Failure("invalid_argument", "operation must be an object")
        tool = operation.get("tool")
        if not isinstance(tool, str) or tool not in _FIELDS:
            raise _Failure("unsupported_operation", "Only official desktop helper operations are accepted")
        if set(operation) - (_FIELDS[tool] | {"tool", "snapshotId"}):
            raise _Failure("invalid_argument", "Unsupported operation fields")
        try:
            encoded = json.dumps(operation, allow_nan=False)
            if len(encoded) > 2 * 1024 * 1024 or "\\u0000" in encoded:
                raise ValueError()
            result = json.loads(encoded)
        except (TypeError, ValueError, OverflowError):
            raise _Failure("invalid_argument", "Operation must contain bounded JSON data") from None
        for flag in ("restoreWindow", "activate", "noScreenshot"):
            if flag in result and type(result[flag]) is not bool:
                raise _Failure("invalid_argument", flag + " must be a boolean")
        if tool not in {"handshake", "list_apps"} and (not isinstance(result.get("app"), str) or not result["app"].strip()):
            raise _Failure("invalid_argument", "app is required")
        mutating = tool in MUTATE or (tool == "get_app_state" and result.get("restoreWindow") is True)
        if mutating and self._owner not in (None, session_id):
            raise _Failure("busy", "Another session holds the desktop lease")
        prior = self._snapshots.get(session_id)
        if mutating or result.get("root") is not None:
            if prior is None:
                raise _Failure("snapshot_required", "Get a fresh app snapshot in this session before acting")
            snapshot = prior["snapshot"]
            if result.pop("snapshotId", None) != snapshot.get("snapshotId"):
                raise _Failure("stale_snapshot", "snapshotId must match this session's latest snapshot")
            for field in ("element", "fromElement", "toElement", "root"):
                record = result.get(field)
                if record is None:
                    continue
                if not isinstance(record, dict) or type(record.get("index")) is not int:
                    raise _Failure("stale_element", "Use an element record from the current snapshot")
                if record["index"] == 0 and prior.get("scoped"):
                    raise _Failure("unsupported_element", "Take a full app snapshot before targeting a subtree root")
                saved = next((item for item in snapshot.get("elements", [])
                              if item.get("index") == record["index"]), None)
                if saved is None or "runtimeId" not in record or any(saved.get(k) != v for k, v in record.items()):
                    raise _Failure("stale_element", "Element record does not match the current snapshot")
                result[field] = copy.deepcopy(saved)
            if tool != "launch_app":
                app = snapshot.get("app", {})
                aliases = {prior["query"], str(app.get("name", "")), str(app.get("bundleId", "")),
                           str(app.get("bundleIdentifier", "")), "pid:" + str(app.get("pid", ""))}
                if result["app"].casefold() not in {s.casefold() for s in aliases}:
                    raise _Failure("stale_snapshot", "Action app differs from the observed app")
                if ("windowId" in result and result["windowId"] != snapshot.get("windowId")) or "windowIndex" in result:
                    raise _Failure("stale_snapshot", "Action window differs from the observed window")
                if "windowBounds" in result and result["windowBounds"] != snapshot.get("windowBounds"):
                    raise _Failure("stale_snapshot", "Action bounds differ from the observed window")
                result["app"] = "pid:" + str(app["pid"])
                result["windowId"] = snapshot["windowId"]
                if snapshot.get("windowBounds") is not None and tool != "get_app_state":
                    result["windowBounds"] = copy.deepcopy(snapshot["windowBounds"])
        else:
            result.pop("snapshotId", None)
        if tool == "get_app_state":
            result.setdefault("restoreWindow", False)
        return result, mutating

    @staticmethod
    def _image_size(data, image_format):
        if image_format == "png" and data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 33 and data[12:16] == b"IHDR":
            at, saw_data = 8, False
            while at + 12 <= len(data):
                size = int.from_bytes(data[at:at + 4], "big")
                end = at + 12 + size
                if end > len(data):
                    break
                kind = data[at + 4:at + 8]
                chunk = data[at + 4:at + 8 + size]
                checksum = int.from_bytes(data[at + 8 + size:end], "big")
                if zlib.crc32(chunk) != checksum:
                    break
                saw_data |= kind == b"IDAT"
                if kind == b"IEND" and size == 0 and end == len(data) and saw_data:
                    return struct.unpack(">II", data[16:24])
                at = end
        if image_format == "jpeg" and data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9":
            at = 2
            while at + 4 <= len(data):
                if data[at] != 255:
                    break
                while at < len(data) and data[at] == 255:
                    at += 1
                if at >= len(data):
                    break
                marker = data[at]
                at += 1
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    continue
                length = int.from_bytes(data[at:at + 2], "big")
                if length < 2 or at + length > len(data):
                    break
                if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF} and length >= 7:
                    height, width = struct.unpack(">HH", data[at + 3:at + 7])
                    return width, height
                at += length
        raise _Failure("invalid_screenshot", "Helper returned an invalid screenshot encoding")

    def _snapshot(self, response):
        snapshot = response.get("snapshot")
        if snapshot is None:
            return None
        if (not isinstance(snapshot, dict) or not isinstance(snapshot.get("snapshotId"), str)
                or not snapshot["snapshotId"] or not isinstance(snapshot.get("app"), dict)
                or type(snapshot["app"].get("pid")) is not int
                or type(snapshot.get("windowId")) is not int
                or not isinstance(snapshot.get("elements"), list)
                or any(not isinstance(e, dict) for e in snapshot["elements"])):
            raise _Failure("protocol_error", "Helper returned an invalid snapshot")
        snapshot.pop("screenshotPath", None)
        snapshot.pop("screenshotMimeType", None)
        encoded = snapshot.get("screenshotBase64")
        if encoded is not None:
            if not isinstance(encoded, str) or len(encoded) > 4 * ((_MAX_IMAGE + 2) // 3):
                raise _Failure("invalid_screenshot", "Screenshot exceeds the local payload limit")
            try:
                data = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError):
                raise _Failure("invalid_screenshot", "Screenshot base64 was invalid") from None
            image_format = snapshot.get("screenshotFormat")
            width, height = self._image_size(data, image_format)
            if (not 0 < width <= 32768 or not 0 < height <= 32768
                    or type(snapshot.get("screenshotWidth")) is not int
                    or type(snapshot.get("screenshotHeight")) is not int
                    or width != snapshot.get("screenshotWidth") or height != snapshot.get("screenshotHeight")):
                raise _Failure("invalid_screenshot", "Screenshot dimensions do not match the image")
            folder = self.state_dir / "screenshots"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / (uuid.uuid4().hex + (".png" if image_format == "png" else ".jpg"))
            with path.open("xb") as stream:
                stream.write(data)
            snapshot["screenshotPath"] = str(path)
            snapshot["screenshotMimeType"] = "image/png" if image_format == "png" else "image/jpeg"
        return snapshot

    @staticmethod
    def _write(process, payload, completion):
        try:
            process.stdin.write(payload)
            process.stdin.flush()
            completion.put_nowait({"written": True})
        except (OSError, ValueError, UnicodeError):
            completion.put_nowait(_EOF)

    def call(self, operation: dict, session_id: str, authorization=None) -> dict:
        submitted = False
        generation = None
        with self._guard:
            entry_generation = self._generation
        with self._serial:
            try:
                with self._guard:
                    if self._closed or not self._enabled or entry_generation != self._generation:
                        raise _Failure("disabled", "Desktop access is disabled")
                    if authorization is not None:
                        authorization()
                    self._expire()
                    prepared, mutating = self._validate(operation, session_id)
                    if mutating and self._owner not in (None, session_id):
                        return self._error("busy", "Another session holds the desktop lease")
                    if mutating:
                        self._owner = session_id
                        self._lease_until = self._clock() + self.LEASE_SECONDS
                process, responses, generation = self._ensure_started(authorization)
                with self._guard:
                    if generation != self._generation or not self._enabled:
                        raise _Failure("disabled", "Desktop access was disabled")
                    if authorization is not None:
                        authorization()
                    self._counter += 1
                    prepared["requestId"] = self._counter
                payload = json.dumps(prepared, ensure_ascii=False, allow_nan=False) + "\n"
                # Pipe writes may block. A separate writer keeps disable/close responsive,
                # and its outcome is bounded by the same request deadline.
                submitted = True
                completion = queue.Queue(maxsize=1)
                threading.Thread(target=self._write, args=(process, payload, completion), daemon=True).start()
                self._wait(completion, generation, self._request_timeout, submitted=True)
                response = self._wait(responses, generation, self._request_timeout, submitted=True)
                if response.pop("requestId", None) != prepared["requestId"] or type(response.get("ok")) is not bool:
                    raise _Failure("protocol_error", "Desktop helper response did not match its request", True)
                snapshot = self._snapshot(response)
                with self._guard:
                    if generation != self._generation or not self._enabled:
                        raise _Failure("disabled", "Desktop access was disabled; inspect before retrying", True)
                    if mutating:
                        self._snapshots.clear()
                        self._lease_until = self._clock() + self.LEASE_SECONDS
                    if response.get("ok") and snapshot is not None:
                        saved = copy.deepcopy(snapshot)
                        saved.pop("screenshotBase64", None)
                        self._snapshots[session_id] = {"snapshot": saved, "query": operation["app"],
                                                       "scoped": prepared.get("root") is not None}
                    elif mutating:
                        self._snapshots.pop(session_id, None)
                if mutating and not response["ok"]:
                    response.setdefault("execution_state", "unknown")
                return response
            except _Failure as exc:
                # Validation failures leave a healthy helper alone. Any transport or
                # response failure fences its pipe and makes stale snapshots unusable.
                if generation is not None or exc.code in {"helper_start_failed", "helper_exited", "protocol_error", "timeout"}:
                    with self._guard:
                        process = self._detach()
                    self._kill(process)
                return self._error(exc.code, exc.message, exc.unknown or submitted)
            except (OSError, ValueError, TypeError, KeyError, UnicodeError):
                with self._guard:
                    process = self._detach()
                self._kill(process)
                return self._error("helper_failed", "Desktop helper operation failed; inspect before retrying", submitted)
