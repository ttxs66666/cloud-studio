"""Authenticated, fixed local studio provisioning and lifecycle operations."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re

from aiohttp import web
from instance_registry import GATEWAY_GID, MAX_RECORD_SIZE, trusted_directory, trusted_record

SOCKET = os.environ.get("CLOUD_STUDIO_MANAGER_SOCKET", "/run/cloud-studio/manager.sock")
CAPABILITIES = Path(os.environ.get("CLOUD_STUDIO_CREATORS_FILE", "/etc/cloud-studio/creators.json"))
ROLE_LIMIT = MAX_RECORD_SIZE
OPERATION_ID = re.compile(r"[0-9a-f]{32}")
USERNAME = re.compile(r"i-[0-9a-f]{24}")
STATES = {"pending_confirmation", "queued", "running", "succeeded", "failed"}
LIFECYCLE_ACTIONS = frozenset(("start", "stop", "restart", "destroy"))
ALL_ACTIONS = frozenset(("preview", "create", "status", "recent", *LIFECYCLE_ACTIONS))
FAILURE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
PREVIEW_CHECKS = ("diskHeadroom", "memoryHeadroom", "templateFiles", "exitGuard", "egressSocket", "accountGateway")
PREVIEW_SIZES = ("volumeBytes", "memoryLimitBytes", "diskFreeBytes", "memoryAvailableBytes")
_role_cache = None


def stamp(path, info):
    return (path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def allowed_by_file(account, *, path: Path = CAPABILITIES, gateway_gid: int = GATEWAY_GID):
    global _role_cache
    if os.name != "posix":
        return False
    try:
        info = path.lstat()
        gid = gateway_gid or os.getegid()
        if not trusted_directory(path.parent.lstat()) or not trusted_record(info, gid):
            raise PermissionError()
        key = stamp(path, info)
        if _role_cache is None or _role_cache[0] != key:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not trusted_record(info, gid):
                    raise PermissionError()
                raw = stream.read(ROLE_LIMIT + 1)
                if len(raw) > ROLE_LIMIT:
                    raise ValueError()
                creators = json.loads(raw)
            if not isinstance(creators, list) or not all(isinstance(item, str) and item for item in creators):
                raise ValueError()
            _role_cache = stamp(path, info), frozenset(creators)
        return account in _role_cache[1]
    except (OSError, ValueError, RecursionError):
        _role_cache = None
        return False


async def call_manager(account, action, params, *, socket_path: str = SOCKET):
    reader, writer = await asyncio.open_unix_connection(socket_path, limit=65536)
    try:
        writer.write(json.dumps({"account": account, "action": action, "params": params}).encode() + b"\n")
        await writer.drain()
        raw = await reader.readline()
        if len(raw) > 64000 or not raw.endswith(b"\n"):
            raise ValueError("invalid manager reply")
        return json.loads(raw)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except ConnectionError:
            pass


def required_creator(profiles, request):
    account = profiles._authenticate(request, allow_creation_query=True)
    if not profiles.can_create_isolated(account):
        raise profiles.reject(403, "forbidden")
    return account


def project_job(result, expected_id=None):
    keys = ("operationId", "instanceId", "name", "username", "state", "failureCode")
    if not isinstance(result, dict) or not all(isinstance(result.get(key), str) for key in keys):
        raise ValueError("invalid manager reply")
    operation, instance, name, username, state, failure = (result[key] for key in keys)
    if (
        not OPERATION_ID.fullmatch(operation)
        or (expected_id is not None and operation != expected_id)
        or not USERNAME.fullmatch(username)
        or instance not in (username + "-orca", username + "-t3")
        or not 1 <= len(name) <= 64
        or state not in STATES
        or (failure and (state != "failed" or not FAILURE_CODE.fullmatch(failure)))
    ):
        raise ValueError("invalid manager result")
    projected = {key: result[key] for key in keys}
    if result.get("kind") in ("orca", "t3"):
        projected["kind"] = result["kind"]
    else:
        projected["kind"] = "t3" if instance.endswith("-t3") else "orca"
    return projected


def project_lifecycle(result, expected_instance=None):
    if not isinstance(result, dict):
        raise ValueError("invalid lifecycle reply")
    instance_id = result.get("instanceId")
    status = result.get("status")
    action = result.get("action")
    if (
        not isinstance(instance_id, str)
        or (expected_instance is not None and instance_id != expected_instance)
        or not isinstance(status, str)
        or status not in ("running", "stopped", "destroyed")
        or action not in LIFECYCLE_ACTIONS
    ):
        raise ValueError("invalid lifecycle result")
    return {"instanceId": instance_id, "action": action, "status": status}


def project_result(action, result, params):
    if not isinstance(result, dict):
        raise ValueError("invalid manager result")
    if action == "preview":
        name, checks = result.get("name"), result.get("existingTemplateChecks")
        kind = result.get("kind", "orca")
        if (
            not isinstance(name, str)
            or not 1 <= len(name) <= 64
            or not isinstance(checks, dict)
            or any(type(checks.get(key)) is not bool for key in PREVIEW_CHECKS)
            or any(type(result.get(key)) is not int or not 0 <= result[key] <= 9007199254740991 for key in PREVIEW_SIZES)
            or result["volumeBytes"] == 0
            or result["memoryLimitBytes"] == 0
            or kind not in ("orca", "t3")
            or ("kind" in params and params["kind"] != kind)
        ):
            raise ValueError("invalid manager preview")
        return {
            "name": name,
            "kind": kind,
            "existingTemplateChecks": {key: checks[key] for key in PREVIEW_CHECKS},
            **{key: result[key] for key in PREVIEW_SIZES},
        }
    if action == "recent":
        jobs = result.get("jobs")
        if not isinstance(jobs, list) or len(jobs) > 30:
            raise ValueError("invalid manager jobs")
        return {"jobs": [project_job(job) for job in jobs]}
    if action in LIFECYCLE_ACTIONS:
        return project_lifecycle(result, params.get("instanceId"))
    return project_job(result, params.get("operationId") if action == "status" else None)


async def handle(profiles, request):
    if list(request.query.items()) != [("view", "instance-creation")]:
        raise profiles.reject(405, "unsupported_request")
    account = required_creator(profiles, request)
    profiles.gateway.rate.check("instance-creation", account, 120)
    data = await profiles.gateway.body(request)
    if (
        set(data) != {"action", "params"}
        or data["action"] not in ALL_ACTIONS
        or not isinstance(data["params"], dict)
    ):
        raise profiles.reject(400, "invalid_request")
    if data["action"] in ("create", "destroy"):
        profiles.gateway.rate.check("instance-submit", account, 12)
    required_creator(profiles, request)
    caller = getattr(profiles.gateway, "manager_caller", None)
    socket_path = profiles.gateway.config.get("managerSocket", SOCKET)
    try:
        if caller is not None:
            result = await asyncio.wait_for(caller(account, data["action"], data["params"]), 25)
        else:
            result = await asyncio.wait_for(call_manager(account, data["action"], data["params"], socket_path=socket_path), 25)
        if not isinstance(result, dict):
            raise ValueError()
        if result.get("ok") is True:
            public = project_result(data["action"], result.get("result"), data["params"])
            if data["action"] == "destroy":
                slug = public["instanceId"].rsplit("-", 1)[0]
                profiles.gateway.account_store.disable_instance_accounts(slug, actor=account)
        else:
            status, message = result.get("status"), result.get("message")
            if status not in (400, 403, 404, 409, 503) or not isinstance(message, str) or not 1 <= len(message) <= 120:
                raise ValueError()
            public = {"error": "instance_request_failed", "message": message}
    except (OSError, TimeoutError, ValueError, RecursionError):
        raise profiles.reject(503, "instance_manager_unavailable") from None
    required_creator(profiles, request)
    return web.json_response(public, status=200 if result.get("ok") is True else status)
