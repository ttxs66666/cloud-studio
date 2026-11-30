"""Per-conversation PC selection and authorization with no routing fallback.

The relay owns registry.json and epoch enforcement. This module only reads that
registry and writes private session selection/task-reference files.
"""
from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import threading
import time
import uuid

from mcp.server.fastmcp import FastMCP


# Adding an implementation is not approval to expose a new PC capability.
# Only extend this fixed catalog after the user has approved the new tools.
APPROVED_TOOL_NAMES = frozenset({
    'list_devices', 'select_device', 'pair_control', 'control_status',
    'end_pairing', 'get_context', 'read_file', 'write_file', 'edit_file',
    'search_files', 'list_directory', 'make_directory', 'move_file',
    'read_image', 'start_process', 'write_stdin', 'read_output', 'desktop',
    'desktop_release', 'execute_command', 'start_task', 'check_status',
    'read_log', 'stop_task', 'list_dir', 'upload', 'download',
})


class RoutingError(Exception):
    pass


_active = contextvars.ContextVar("orca_pc_operation", default=None)
_locks = {}
_locks_guard = threading.Lock()
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")


def session_id():
    try:
        value = json.loads(os.environ.get("ORCA_LOCAL_CONTEXT", "{}"))["session"]
    except (ValueError, KeyError, TypeError):
        raise RoutingError("Session identity missing; CLI callers must use --session ID") from None
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise RoutingError("Invalid session identity")
    return value


def registry():
    path = Path(os.environ.get("ORCA_PC_REGISTRY", "/var/lib/orca-pc-relay/registry.json"))
    try:
        with path.open(encoding="utf-8") as source:
            value = json.load(source)
        rows = value["devices"]
        if not isinstance(rows, list) or len(rows) > 256:
            raise ValueError
        result, ports = {}, set()
        for row in rows:
            device = row["device_id"]
            epoch = row["epoch"]
            if (not isinstance(device, str) or not _ID.fullmatch(device) or device in result
                    or not isinstance(row["display_name"], str) or not 1 <= len(row["display_name"]) <= 256
                    or type(row["online"]) is not bool
                    or type(row["port"]) is not int or not 47800 <= row["port"] <= 65535
                    or row["port"] in ports
                    or type(epoch) not in (int, str) or not _ID.fullmatch(str(epoch))
                    or not isinstance(row["token_file"], str) or not Path(row["token_file"]).is_absolute()):
                raise ValueError
            result[device] = {key: row[key] for key in
                              ("device_id", "display_name", "port", "token_file", "online", "epoch")}
            ports.add(row["port"])
        return result
    except (OSError, ValueError, KeyError, TypeError):
        raise RoutingError("Device registry is unavailable or invalid") from None


def list_devices():
    rows = registry()
    selected = None
    # Listing alone must also work on a new installation before its first
    # selection directory exists. No lock file is needed to report that state.
    if _state_path(session_id()).exists():
        with _locked_session(persist=False) as state:
            selected = state["selected"]
    selected_device = None
    if selected is not None:
        row = rows.get(selected["device_id"])
        selected_device = {**public_device(row or selected), "online": bool(row and row["online"])}
    return {"devices": [_public_registry_device(row) for row in rows.values()],
            "selected_device": selected_device,
            "selection_required": selected is None and len(rows) > 1}


def _state_root():
    return Path(os.environ.get("ORCA_PC_SELECTIONS", "/var/lib/orca/local-pc/selections"))


def _state_path(sid):
    return _state_root() / (hashlib.sha256(sid.encode()).hexdigest() + ".json")


def _read_state(path, sid):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        selected = state.get("selected")
        if state.get("session") != sid or not isinstance(state.get("tasks"), dict):
            raise ValueError
        if selected is not None:
            if not isinstance(selected, dict) or not {"device_id", "display_name", "epoch", "port", "token_file"} <= selected.keys():
                raise ValueError
            if not isinstance(selected["device_id"], str) or not _ID.fullmatch(selected["device_id"]):
                raise ValueError
        state["selected"] = selected
        return state
    except FileNotFoundError:
        return {"version": 1, "session": sid, "selected": None, "tasks": {}}
    except (OSError, ValueError, TypeError, AttributeError):
        raise RoutingError("Session selection state is invalid; use a new session") from None


@contextlib.contextmanager
def _locked_session(*, persist=True):
    sid = session_id()
    path = _state_path(sid)
    root = path.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    stem = path.stem
    lock_path = path.with_suffix(".lock")
    with _locks_guard:
        thread_lock = _locks.setdefault(str(lock_path), threading.RLock())
    if not thread_lock.acquire(timeout=120):
        raise RoutingError("Another operation still holds this session selection")
    try:
        with lock_path.open("a+b") as lock:
            os.chmod(lock_path, 0o600)
            lock.seek(0, 2)
            if not lock.tell():
                lock.write(b"0"); lock.flush()
            deadline = time.monotonic() + 120
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, OSError):
                    if time.monotonic() >= deadline:
                        raise RoutingError("Another operation still holds this session selection") from None
                    time.sleep(0.05)
            try:
                state = _read_state(path, sid)
                yield state
            finally:
                # A received task reference must persist even if later processing fails.
                if persist and "state" in locals():
                    temporary = root / (stem + "." + uuid.uuid4().hex + ".tmp")
                    try:
                        with temporary.open("x", encoding="utf-8") as target:
                            os.chmod(temporary, 0o600)
                            json.dump(state, target, ensure_ascii=True)
                            target.flush(); os.fsync(target.fileno())
                        os.replace(temporary, path)
                    finally:
                        temporary.unlink(missing_ok=True)
                if os.name == "nt":
                    import msvcrt
                    lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    finally:
        thread_lock.release()


def select_device(device_id):
    if not isinstance(device_id, str) or not _ID.fullmatch(device_id):
        raise RoutingError("Invalid device_id; use an ID returned by list_devices")
    with _locked_session() as state:
        row = registry().get(device_id)
        if not row or not row["online"]:
            raise RoutingError("Selected device is unavailable; no other device was selected")
        state["selected"] = row
        return {"selected_device": public_device(row), "session": state["session"]}


def public_device(row):
    return {key: row[key] for key in ("device_id", "display_name", "epoch")}


def _public_registry_device(row):
    return {**public_device(row), "online": row["online"]}


def current():
    active = _active.get()
    if active is None:
        raise RoutingError("No selected operation; call list_devices then select_device(device_id)")
    selected = active["selected"]
    now = registry().get(selected["device_id"])
    if not now or not now["online"]:
        raise RoutingError("Selected device is offline; no fallback is permitted")
    if any(now[key] != selected[key] for key in ("epoch", "port", "token_file")):
        raise RoutingError("Selected device changed during this operation; outcome may be unknown; inspect before any new mutation")
    return now


def connection():
    row = current()
    try:
        with open(row["token_file"], encoding="utf-8") as source:
            token = source.read(16385).strip()
        if not token or len(token) > 16384 or any(c.isspace() for c in token):
            raise ValueError
    except (OSError, ValueError, UnicodeError):
        raise RoutingError("Selected device cloud token is unavailable or invalid") from None
    return f'http://127.0.0.1:{row["port"]}', token, str(row["epoch"])


def task_params(params):
    """Only references issued in this conversation for this device may target tasks.

    The worker additionally checks proof ownership and its own task lifetime.
    """
    if "task_id" not in params or params["task_id"] is None:
        return params
    active = _active.get()
    reference = active["state"]["tasks"].get(params["task_id"])
    row = current()
    if not reference or reference["device_id"] != row["device_id"]:
        raise RoutingError("Task reference belongs to another device or session; select its original device first")
    return {**params, "task_id": reference["raw"]}


def bind_tasks(value):
    active = _active.get()
    row = active["selected"]
    if isinstance(value, list):
        return [bind_tasks(child) for child in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, child in value.items():
        if key == "task_id" and isinstance(child, str) and child:
            binding = {"device_id": row["device_id"], "raw": child}
            references = active["state"]["tasks"]
            # Older state may also contain an epoch; retain the same public UUID.
            reference = next((ref for ref, saved in references.items()
                              if all(saved.get(key) == value for key, value in binding.items())), None)
            if reference is None:
                if len(references) >= 10000:
                    raise RoutingError("Session task reference limit reached; use a new session")
                reference = "pc-task-" + uuid.uuid4().hex
                references[reference] = binding
            result[key] = reference
        else:
            result[key] = bind_tasks(child)
    return result


def _choose_device(state, device_id, auto_select):
    selected = state["selected"]
    rows = registry()
    if device_id is not None:
        if not isinstance(device_id, str) or not _ID.fullmatch(device_id):
            raise RoutingError("Invalid device_id; use an ID returned by pc_list_devices")
        row = rows.get(device_id)
        if row is None:
            raise RoutingError("That PC is not registered. Check its ID with pc_list_devices.")
        if not row["online"]:
            raise RoutingError("That PC is offline. Connect it from the Orca desktop app.")
        return row
    if selected is not None:
        now = rows.get(selected["device_id"])
        if not now or not now["online"]:
            raise RoutingError("The selected PC is offline or unavailable. Reconnect it or explicitly choose another PC with pc_connect(device_id=...).")
        if any(now[key] != selected[key] for key in ("port", "token_file")):
            raise RoutingError("The selected PC's endpoint changed. Confirm its ID with pc_list_devices and reselect it explicitly with pc_connect(device_id=...).")
        return now
    if not auto_select:
        raise RoutingError("No PC is selected for this conversation. Use pc_connect to select one.")
    if not rows:
        raise RoutingError("No PCs are registered. Open 本机工具 in the Orca desktop app to connect a PC.")
    if len(rows) > 1:
        raise RoutingError("Multiple PCs are registered. Use pc_list_devices and choose one by ID with pc_connect(device_id=...).")
    row = next(iter(rows.values()))
    if not row["online"]:
        raise RoutingError("The registered PC is offline. Connect it from the Orca desktop app.")
    return row


@contextlib.contextmanager
def operation(*, device_id=None, auto_select=False):
    if _active.get() is not None:
        if device_id is not None:
            raise RoutingError("Cannot select a device during a PC operation")
        yield
        return
    with _locked_session() as state:
        # Only a NEW operation may adopt a replacement transport. Nested calls
        # remain pinned to this snapshot and never replay a failed request.
        selected = _choose_device(state, device_id, auto_select)
        state["selected"] = selected
        token = _active.set({"state": state, "selected": dict(selected)})
        try:
            current()
            yield
        finally:
            _active.reset(token)


def _inspect_control(rpc):
    result = rpc("control_status", {})
    if type(result.get("authorized")) is not bool or result.get("auth_mode") not in ("totp", "hybrid", "off"):
        raise RoutingError("Selected PC returned an invalid control status")
    return {key: result[key] for key in (
        "authorized", "auth_mode", "authentication_enabled", "authorization_source",
        "control_state", "control_paused", "local_access_enabled", "totp_configured",
    ) if key in result}


def _authorization_request(status):
    """Explain which human action is needed; None means local consent can be claimed."""
    mode = status["auth_mode"]
    if mode != "off" and status.get("control_state") == "authorized":
        return "release_required", "The PC already has a different control authorization. Ask the user to release it in the local Orca panel."
    if mode == "off":
        if status.get("control_paused") is False:
            return None
        return "local_enable_required", "Control is paused. Ask the user to enable it in the local Orca panel."
    if mode == "hybrid" and status.get("local_access_enabled") is True and status.get("control_paused") is False:
        return None
    if status.get("control_state") == "locked":
        return "authenticator_locked", "Authenticator verification is temporarily locked. Inspect again later or ask the user to enable local access in the Orca panel if available."
    if status.get("totp_configured") is False:
        return "authenticator_setup_required", "Ask the user to set up the authenticator in the local Orca panel."
    return "totp_required", "Ask the user for their current six-digit authenticator code and call pc_connect(code=...)."


def control_status(*, rpc):
    with operation():
        return {"selected_device": _public_registry_device(current()), **_inspect_control(rpc)}


def connect(device_id=None, code=None, *, rpc):
    if code is not None and (not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code)):
        raise RoutingError("Use the user's current six-digit authenticator code")
    with operation(device_id=device_id, auto_select=True):
        status = _inspect_control(rpc)
        if not status["authorized"]:
            request = _authorization_request(status)
            if request is not None:
                action, message = request
                if code is None or action != "totp_required":
                    return {"selected_device": _public_registry_device(current()), **status,
                            "action": action, "message": message}
                rpc("pair_control", {"code": code})
        context = rpc("get_context", {})
        if not status["authorized"]:
            status = _inspect_control(rpc)
            if not status["authorized"]:
                raise RoutingError("Control changed during connection. Check the selected PC with pc_connect before trying again.")
        return {"selected_device": _public_registry_device(current()), **status, "context": context}


@contextlib.contextmanager
def authorized_operation(rpc):
    with operation(auto_select=True):
        status = _inspect_control(rpc)
        if not status["authorized"]:
            request = _authorization_request(status)
            if request is not None:
                raise RoutingError(request[1])
            rpc("get_context", {})
        yield


class RoutedMCP(FastMCP):
    def add_tool(self, fn, *args, **kwargs):
        # FastMCP.tool delegates here too. Guard the exposed name, including
        # explicit aliases, before it can enter discovery or call dispatch.
        name = kwargs.get('name', args[0] if args else None) or fn.__name__
        if name not in APPROVED_TOOL_NAMES:
            return
        return super().add_tool(fn, *args, **kwargs)

    def tool(self, *args, **kwargs):
        # Keep Local-PC tools discoverable while loading their schemas on demand.
        # Selection and authorization still gate every routed RPC.
        kwargs['meta'] = {**(kwargs.get('meta') or {}), 'anthropic/alwaysLoad': False}
        register = super().tool(*args, **kwargs)
        def decorate(function):
            if function.__name__ in ("list_devices", "select_device"):
                return register(function)
            @functools.wraps(function)
            def routed(*args, **kwargs):
                with operation():
                    return function(*args, **kwargs)
            # Resolve annotations in the original module before FastMCP inspects
            # the wrapper (vps_mcp uses future annotations).
            routed.__signature__ = inspect.signature(function, eval_str=True)
            return register(routed)
        return decorate
