"""Bounded transfer of regular files through directory descriptors on Linux.

Small files (<= 1 MiB) use inline batch RPC; larger files stream over /stream/read
and /stream/write, and files exceeding the configured threshold (default 10 MiB)
automatically request the direct data lane when a relay route is active.
"""
from __future__ import annotations

import base64
from collections import Counter
from contextlib import ExitStack, contextmanager
import hashlib
import ntpath
import os
from pathlib import PurePosixPath
import secrets
import stat

import client_stream
import vps_mcp as bridge


TRANSFER_ROOT = PurePosixPath(os.environ.get("CLOUD_STUDIO_TRANSFER_ROOT", "/workspace/transfers"))
MAX_FILES = 128
SMALL_BULK_MAX_BYTES = bridge.BULK_MAX_BYTES
LARGE_FILE_DIRECT_BYTES = int(os.environ.get("CLOUD_STUDIO_LARGE_FILE_DIRECT_BYTES", str(10 * 1024 * 1024)))
MAX_FILE_BYTES = 512 * 1024 * 1024          # 512 MiB per file cap
MAX_BYTES = 1024 * 1024 * 1024              # 1 GiB per batch cap
_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _relative_path(value):
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        raise ValueError("server_path must be an absolute path inside /workspace/transfers")
    if ".." in value.split("/") or "\x00" in value or len(value) > 4096:
        raise ValueError("Invalid server_path")
    try:
        parts = PurePosixPath(value).relative_to(TRANSFER_ROOT).parts
    except ValueError:
        raise ValueError("server_path must be inside /workspace/transfers") from None
    if not parts:
        raise ValueError("server_path must name a file")
    return parts


@contextmanager
def _parent(parts, *, create=False):
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise ValueError("The secure transfer workspace requires Linux directory descriptors")
    with ExitStack() as stack:
        current = os.open("/", _DIRECTORY_FLAGS)
        stack.callback(os.close, current)
        for index, part in enumerate((*TRANSFER_ROOT.parts[1:], *parts[:-1])):
            if create and index >= len(TRANSFER_ROOT.parts) - 1:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=current)
                except FileExistsError:
                    pass
            current = os.open(part, _DIRECTORY_FLAGS, dir_fd=current)
            stack.callback(os.close, current)
        yield current


def _regular_file(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Only regular files with one hard link may be transferred")


def _check_target(parent, name):
    try:
        existing = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    _regular_file(existing)


def _write(parts, contents):
    with _parent(parts, create=True) as parent:
        name = parts[-1]
        _check_target(parent, name)
        stage = ".cs-xfer-" + secrets.token_hex(16)
        fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(contents)
                output.flush()
                os.fsync(output.fileno())
            _check_target(parent, name)
            os.replace(stage, name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(stage, dir_fd=parent)
            except FileNotFoundError:
                pass


def _result(data, path):
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise bridge.BridgeError("The PC returned an invalid file result", unknown=True)
    response = data[0]
    if response.get("path") != path:
        raise bridge.BridgeError("The PC returned a different file path", unknown=True)
    if response.get("status") != "success":
        raise bridge.BridgeError(response.get("error") or "The PC rejected the file transfer")
    return response


def _send_stream(source, before, remote, verify):
    size = before.st_size
    auto_direct = size > LARGE_FILE_DIRECT_BYTES
    prefer_route = "direct" if auto_direct else None
    parent_dir = ntpath.dirname(remote)
    if parent_dir:
        bridge._rpc("fs_mkdir", {"path": parent_dir})
    opened = bridge._rpc("fs_open_write", {"path": remote, "verify": verify})
    transfer_id = opened.get("transfer_id")
    if not isinstance(transfer_id, str) or not transfer_id:
        raise bridge.BridgeError("The PC did not return a transfer identifier", unknown=True)
    origin, token, epoch = bridge.routing.connection()
    hasher = hashlib.sha256() if verify else None
    meta = {}
    committed = False
    try:
        client_stream.upload(
            origin, token, transfer_id, source, size,
            digest=hasher, timeout=120,
            checksum_mode="endpoint" if verify else None,
            epoch=epoch, validate=bridge.routing.current,
            prefer_route=prefer_route, meta=meta,
        )
        if not bridge._same_file(before, os.fstat(source.fileno())):
            raise ValueError("Source file changed during transfer")
        commit_params = {"transfer_id": transfer_id, "expected_size": size, "verify": verify}
        if verify:
            commit_params["sha256"] = hasher.hexdigest()
        result = bridge._rpc("fs_commit", commit_params, timeout=120)
        if (result.get("publication_state") != "published" or result.get("size") != size
                or (verify and result.get("sha256") != hasher.hexdigest())):
            raise bridge.BridgeError("PC publication could not be confirmed", unknown=True)
        committed = True
    except client_stream.StreamError as exc:
        raise bridge.BridgeError(str(exc), unknown=exc.unknown, details=exc.details) from None
    finally:
        if not committed:
            try:
                bridge._rpc("fs_abort", {"transfer_id": transfer_id}, timeout=15)
            except Exception:
                pass
    extra = {"auto_direct": auto_direct}
    if meta.get("route_used"):
        extra["route"] = meta["route_used"]
    if verify:
        extra["sha256"] = hasher.hexdigest()
    return size, extra


def _send(local, remote, verify, remaining):
    with _parent(local) as parent:
        fd = os.open(local[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            before = os.fstat(source.fileno())
            _regular_file(before)
            size = before.st_size
            if size > MAX_FILE_BYTES or size > remaining:
                raise ValueError("Transfer size exceeds the allowed limit")
            if size <= SMALL_BULK_MAX_BYTES:
                contents = source.read(size + 1)
                if len(contents) != size or not bridge._same_file(before, os.fstat(source.fileno())):
                    raise ValueError("Source file changed during transfer")
                entry = {"path": remote, "type": "file", "size": size,
                         "data": base64.b64encode(contents).decode("ascii")}
                if verify:
                    entry["sha256"] = hashlib.sha256(contents).hexdigest()
                reply = bridge._rpc("fs_write_many", {"entries": [entry], "verify": verify})
                result = _result(reply.get("entries"), remote)
                if (result.get("publication_state") != "published" or result.get("size") != size
                        or (verify and (result.get("verified") is not True or result.get("sha256") != entry["sha256"]))):
                    raise bridge.BridgeError("PC publication could not be confirmed", unknown=True)
                extra = {"auto_direct": False}
                if verify:
                    extra["sha256"] = entry["sha256"]
                return size, extra
            return _send_stream(source, before, remote, verify)


def _fetch_stream(local, remote, size, verify):
    auto_direct = size > LARGE_FILE_DIRECT_BYTES
    prefer_route = "direct" if auto_direct else None
    origin, token, epoch = bridge.routing.connection()
    hasher = hashlib.sha256() if verify else None
    meta = {}
    with _parent(local, create=True) as parent:
        name = local[-1]
        _check_target(parent, name)
        stage = ".cs-xfer-" + secrets.token_hex(16)
        fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as sink:
                try:
                    received = client_stream.download(
                        origin, token, remote, size, sink,
                        digest=hasher, timeout=120,
                        epoch=epoch, validate=bridge.routing.current,
                        prefer_route=prefer_route, meta=meta,
                    )
                except client_stream.StreamError as exc:
                    raise bridge.BridgeError(str(exc), unknown=exc.unknown, details=exc.details) from None
                if received != size:
                    raise bridge.BridgeError("The PC returned an invalid byte count")
                sink.flush()
                os.fsync(sink.fileno())
            extra = {"auto_direct": auto_direct}
            if meta.get("route_used"):
                extra["route"] = meta["route_used"]
            if verify:
                checksum = hasher.hexdigest()
                stat_after = bridge._rpc("fs_stat", {"path": remote, "hash": True}, timeout=120)
                if (not stat_after.get("exists") or stat_after.get("type") != "file"
                        or stat_after.get("size") != size or stat_after.get("sha256") != checksum):
                    raise bridge.BridgeError("Download SHA-256 verification failed")
                extra["sha256"] = checksum
            if bridge.routing.collaborator_operation():
                bridge.routing.current()
            _check_target(parent, name)
            os.replace(stage, name, src_dir_fd=parent, dst_dir_fd=parent)
            return size, extra
        finally:
            try:
                os.unlink(stage, dir_fd=parent)
            except FileNotFoundError:
                pass


def _fetch(local, remote, verify, remaining):
    stat_before = bridge._rpc("fs_stat", {"path": remote, "hash": False})
    if not stat_before.get("exists"):
        raise ValueError("The PC file does not exist")
    if stat_before.get("type") != "file":
        raise ValueError("The PC path must name a regular file")
    size = stat_before.get("size")
    if type(size) is not int or not 0 <= size <= MAX_FILE_BYTES or size > remaining:
        raise ValueError("Transfer size exceeds the allowed limit or the PC returned an invalid size")
    if size <= SMALL_BULK_MAX_BYTES:
        reply = bridge._rpc("fs_read_many", {"paths": [remote], "verify": verify})
        result = _result(reply.get("entries"), remote)
        actual_size, encoded = result.get("size"), result.get("data")
        if result.get("type") != "file":
            raise ValueError("The PC path must name a regular file")
        if type(actual_size) is not int or not 0 <= actual_size <= SMALL_BULK_MAX_BYTES or actual_size > remaining:
            raise ValueError("File size changed during transfer or exceeds small-transfer cap")
        if not isinstance(encoded, str) or len(encoded) != 4 * ((actual_size + 2) // 3):
            raise bridge.BridgeError("The PC returned an invalid byte count")
        contents = base64.b64decode(encoded, validate=True)
        if len(contents) != actual_size:
            raise bridge.BridgeError("The PC returned an invalid byte count")
        extra = {"auto_direct": False}
        if verify:
            checksum = hashlib.sha256(contents).hexdigest()
            if result.get("verified") is not True or checksum != result.get("sha256"):
                raise bridge.BridgeError("Download SHA-256 verification failed")
            extra["sha256"] = checksum
        if bridge.routing.collaborator_operation():
            bridge.routing.current()
        _write(local, contents)
        return actual_size, extra
    return _fetch_stream(local, remote, size, verify)


def transfer(items, verify, direction):
    if not isinstance(items, list) or len(items) > MAX_FILES or type(verify) is not bool:
        return bridge._json({"ok": False, "error": "Provide at most 128 file mappings and a boolean verify flag"})
    results, planned = [], []
    for item in items:
        row = dict(item)
        results.append(row)
        try:
            local = _relative_path(item.get("server_path"))
            remote = bridge._windows_path(item.get("windows_path"))
            destination = ntpath.normcase(remote).casefold() if direction == "upload" else local
            planned.append((local, remote, destination, row))
        except ValueError as error:
            row.update(status="error", error=str(error), publication_state="not_published", verified=False)
    destinations = Counter(item[2] for item in planned)
    total = 0
    work = _send if direction == "upload" else _fetch
    for local, remote, destination, row in planned:
        try:
            if bridge.routing.collaborator_operation():
                bridge.routing.current()
            if destinations[destination] > 1:
                raise ValueError("The batch contains duplicate destinations")
            size, extra = work(local, remote, verify, MAX_BYTES - total)
            row.update(status="success", publication_state="published", size=size, verified=verify, **extra)
            total += size
        except (bridge.BridgeError, bridge.routing.RoutingError, OSError, ValueError) as error:
            unknown = (direction == "upload" and isinstance(error, bridge.BridgeError)
                       and (error.unknown or error.details.get("unknown") is True))
            if unknown:
                bridge.routing.interrupt(str(error))
            row.update(status="unknown" if unknown else "error", error=str(error),
                       publication_state="unknown" if unknown else "not_published", verified=False)
    return bridge._json({"ok": all(row["status"] == "success" for row in results),
                         "direction": direction, "items": results})
