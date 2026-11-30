"""Server stdio MCP facade for the private, reverse-forwarded Windows worker.

Importing this module performs no network access. No RPC is automatically retried.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import math
import ntpath
import os
from pathlib import Path
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing_extensions import TypedDict
import client_stream

import device_routing as routing
import control_auth


CHUNK_SIZE = 1024 * 1024
MAX_HTTP_BODY = 8 * 1024 * 1024
BULK_MAX_BYTES = 1024 * 1024
BULK_MAX_ENTRIES = 128


class TransferItem(TypedDict):
    server_path: str
    windows_path: str


class BridgeError(Exception):
    def __init__(self, message: str, *, unknown: bool = False, details: dict | None = None):
        super().__init__(message)
        self.unknown = unknown
        self.details = details or {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise BridgeError("Worker redirects are forbidden", unknown=True)


def _configuration() -> tuple[str, str, str]:
    try:
        return routing.connection()
    except routing.RoutingError as exc:
        raise BridgeError(str(exc)) from None


def _set_response_timeout(response, seconds: float) -> None:
    # urllib exposes the connected socket through HTTPResponse. read1 below
    # performs at most one buffered socket read, so each read respects the deadline.
    raw = getattr(getattr(response, "fp", None), "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is not None:
        sock.settimeout(max(0.001, seconds))


def _rpc(method: str, params: dict, *, timeout: float = 60) -> dict:
    origin, token, epoch = _configuration()
    try:
        params = routing.task_params(params)
    except routing.RoutingError as exc:
        raise BridgeError(str(exc)) from None
    body = json.dumps({"method": method, "params": params}, ensure_ascii=False).encode("utf-8")
    if len(body) > MAX_HTTP_BODY:
        raise BridgeError("RPC request exceeds the 8 MiB protocol limit")
    request = urllib.request.Request(origin + "/rpc", data=body, method="POST",
                                     headers={"Authorization": "Bearer " + token,
                                              "X-Orca-Control": control_auth.proof(),
                                              "X-Orca-PC-Epoch": epoch, "Content-Type": "application/json", "X-Orca-Client": os.environ.get("ORCA_LOCAL_CONTEXT", "{}")})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    deadline = time.monotonic() + timeout
    try:
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            pieces, total = [], 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                _set_response_timeout(response, remaining)
                read = getattr(response, "read1", response.read)
                piece = read(min(65536, MAX_HTTP_BODY + 1 - total))
                if not piece:
                    break
                pieces.append(piece)
                total += len(piece)
                if total > MAX_HTTP_BODY:
                    raise BridgeError("Worker response exceeds the protocol limit", unknown=True)
            try:
                result = json.loads(b"".join(pieces))
            except (ValueError, UnicodeError):
                raise BridgeError("Worker returned invalid JSON; request outcome unknown", unknown=True) from None
            if not isinstance(result, dict):
                raise BridgeError("Worker returned a non-object response", unknown=True)
            try:
                routing.current()
            except routing.RoutingError as exc:
                # The old worker may already have applied a mutation. Do not
                # expose stale results/task refs or attempt a replacement call.
                raise BridgeError(str(exc), unknown=True) from None
            result = routing.bind_tasks(result)
            if response.status >= 400 or "error" in result:
                # Worker JSON is preserved for command execution-state/error detail.
                raise BridgeError(str(result.get("error", "Worker rejected request")), details=result)
            if method == "get_context":
                result["selected_device"] = routing.public_device(routing.current())
            return result
    except routing.RoutingError as exc:
        raise BridgeError(str(exc)) from None
    except BridgeError:
        raise
    except Exception:
        # Even a connection reset can occur after the worker accepted the body.
        # Never disclose request headers or retry an uncertain request.
        raise BridgeError("Worker connection failed or timed out; request outcome unknown", unknown=True) from None


def _windows_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("Windows path must be absolute without NUL")
    drive, tail = ntpath.splitdrive(value)
    unc = drive.startswith(("\\\\", "//"))
    if not drive or not (tail.startswith(("\\", "/")) or (unc and tail == "")):
        raise ValueError("Windows path must have an absolute drive or UNC share")
    if drive.startswith(("\\\\?", "\\\\.", "//?", "//.")):
        raise ValueError("Windows device paths are forbidden")
    if unc:
        if len(drive.replace("/", "\\").strip("\\").split("\\")) != 2:
            raise ValueError("UNC path must identify a server and share")
    elif len(drive) != 2 or drive[0] not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ" or drive[1] != ":":
        raise ValueError("Invalid Windows drive")
    for part in tail.replace("/", "\\").split("\\"):
        if not part:
            continue
        _windows_name(part)
    return ntpath.normpath(value)


def _windows_name(name: str) -> str:
    if (not isinstance(name, str) or not name or name in (".", "..") or
            name.endswith((".", " ")) or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in name)):
        raise ValueError("Unsafe Windows filename")
    stem = name.split(".", 1)[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} or stem in {
            prefix + number for prefix in ("COM", "LPT") for number in "123456789¹²³"}:
        raise ValueError("Reserved Windows filename")
    return name


def _server_path(value: str) -> Path:
    if (not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or
            "\0" in value or ".." in value.split("/")):
        raise ValueError("server_path must be an absolute server POSIX path without '..' or NUL")
    return Path(value)


def _check_local(path: Path, *, missing_ok: bool = False) -> os.stat_result | None:
    current = Path(path.anchor)
    info = None
    for index, part in enumerate(path.parts[1:]):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if missing_ok:
                return None
            raise
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Local symbolic links/reparse points are forbidden")
        if index < len(path.parts) - 2 and not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(str(current))
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError("Only regular files and directories may be transferred")
    return info if info is not None else path.lstat()


def _same_file(before, after) -> bool:
    return (before.st_size, before.st_mtime_ns, before.st_dev, before.st_ino) == (
        after.st_size, after.st_mtime_ns, after.st_dev, after.st_ino)


def _error(exc: Exception) -> dict:
    unknown = isinstance(exc, BridgeError) and exc.unknown
    return {"status": "unknown" if unknown else "error", "error": str(exc)}


def _binary_transfer(direction, *args, **kwargs):
    """Internal transport only; failures never trigger a second transfer attempt."""
    try:
        origin, token, epoch = _configuration()
        return getattr(client_stream, direction)(origin, token, *args, epoch=epoch,
                                                 validate=routing.current, **kwargs)
    except client_stream.StreamError as exc:
        raise BridgeError(str(exc), unknown=exc.unknown, details=exc.details) from None


def _upload_file(source: Path, target: str, verify: bool) -> dict:
    transfer_id, committing = None, False
    try:
        initial = _check_local(source)
        if not stat.S_ISREG(initial.st_mode):
            raise ValueError("Upload source must be a regular file")
        descriptor = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not _same_file(initial, opened):
                raise ValueError("Upload source changed before opening")
            checksum = hashlib.file_digest(stream, "sha256").hexdigest() if verify else None
            stream.seek(0)
            if not _same_file(opened, os.fstat(stream.fileno())) or not _same_file(initial, _check_local(source)):
                raise ValueError("Upload source changed during checksum")
            _rpc("fs_mkdir", {"path": ntpath.dirname(target)})
            opened_write = _rpc("fs_open_write", {"path": target, "verify": verify})
            transfer_id = opened_write.get("transfer_id")
            if not isinstance(transfer_id, str) or not transfer_id:
                raise BridgeError("Worker returned an invalid transfer id", unknown=True)
            offset = 0
            if type(opened_write.get("stream_protocol")) is int and opened_write["stream_protocol"] == 1:
                offset = _binary_transfer("upload", transfer_id, stream, initial.st_size, None,
                                          **({"checksum_mode": "endpoint"} if verify else {}))
            else:
                while True:
                    chunk = stream.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    result = _rpc("fs_write_chunk", {"transfer_id": transfer_id, "offset": offset,
                                                      "data": base64.b64encode(chunk).decode("ascii")})
                    if result.get("bytes") != len(chunk) or result.get("offset") != offset + len(chunk):
                        raise BridgeError("Worker acknowledged an incorrect chunk size")
                    offset += len(chunk)
            if offset != initial.st_size or not _same_file(opened, os.fstat(stream.fileno())) or not _same_file(initial, _check_local(source)):
                raise ValueError("Upload source changed during transfer")
        params = {"transfer_id": transfer_id, "expected_size": offset, "verify": verify}
        if verify:
            params["sha256"] = checksum
        committing = True
        result = _rpc("fs_commit", params)
        if (result.get("publication_state") != "published" or result.get("size") != offset or
                (verify and result.get("sha256") != checksum)):
            raise BridgeError("Commit response could not confirm a verified publication", unknown=True)
        return {"status": "success", "size": offset, "verified": verify,
                "publication_state": "published",
                **({"sha256": checksum} if verify else {})}
    except Exception as exc:
        uncertain_commit = committing and isinstance(exc, BridgeError) and exc.unknown
        if transfer_id and not uncertain_commit:
            try:
                _rpc("fs_abort", {"transfer_id": transfer_id})
            except Exception:
                pass
        result = _error(exc)
        result["publication_state"] = "unknown" if uncertain_commit else "not_published"
        return result


def _download_file(source: str, target: Path, verify: bool) -> dict:
    temporary = None
    try:
        _check_local(target, missing_ok=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        _check_local(target.parent)
        initial = _rpc("fs_stat", {"path": source, "hash": verify})
        if not initial.get("exists") or initial.get("type") != "file":
            raise ValueError("Download source must be a regular file")
        size = initial.get("size")
        if type(size) is not int or size < 0:
            raise BridgeError("Worker returned an invalid file size")
        checksum, offset = None, 0
        descriptor, temporary = tempfile.mkstemp(prefix="." + target.name + ".bridge-", dir=target.parent)
        with os.fdopen(descriptor, "wb") as stream:
            if type(initial.get("stream_protocol")) is int and initial["stream_protocol"] == 1:
                offset = _binary_transfer("download", source, size, stream, None)
            else:
                while offset < size:
                    length = min(CHUNK_SIZE, size - offset)
                    result = _rpc("fs_read", {"path": source, "offset": offset, "length": length})
                    try:
                        chunk = base64.b64decode(result.get("data", ""), validate=True)
                    except (ValueError, TypeError):
                        raise BridgeError("Worker returned invalid base64") from None
                    if len(chunk) != length or result.get("bytes") != length:
                        raise BridgeError("Worker returned an incomplete file chunk")
                    stream.write(chunk)
                    offset += len(chunk)
            stream.flush()
            os.fsync(stream.fileno())
        final = _rpc("fs_stat", {"path": source, "hash": False})
        if not final.get("exists") or final.get("type") != "file" or any(
                final.get(key) != initial.get(key) for key in ("size", "mtime_ns", "file_identity")):
            raise BridgeError("Download source changed during transfer")
        if verify:
            with open(temporary, "rb") as staged:
                checksum = hashlib.file_digest(staged, "sha256").hexdigest()
            if initial.get("sha256") != checksum:
                raise BridgeError("Download SHA-256 verification failed")
        _check_local(target.parent)
        _check_local(target, missing_ok=True)
        os.replace(temporary, target)
        temporary = None
        return {"status": "success", "size": size, "verified": verify,
                "publication_state": "published",
                **({"sha256": checksum} if verify else {})}
    except Exception as exc:
        result = _error(exc)
        # No local rename has taken place. A read RPC may be uncertain, but the
        # destination is provably preserved by this adapter.
        result["publication_state"] = "not_published"
        return result
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _walk_upload(source: Path, target: str, verify: bool, files: list[dict], planned: list) -> None:
    entry = {"server_path": str(source), "windows_path": target}
    files.append(entry)
    try:
        info = _check_local(source)
        if stat.S_ISREG(info.st_mode):
            planned.append((source, target, entry, info))
            return
        # Directories are included in the bounded write request, preserving empty dirs.
        children = sorted(source.iterdir(), key=lambda p: p.name)
        planned.append((source, target, entry, info))
        for child in children:
            try:
                name = _windows_name(child.name)
            except ValueError as exc:
                files.append({"server_path": str(child), "windows_path": target, **_error(exc)})
                continue
            _walk_upload(child, ntpath.join(target, name), verify, files, planned)
    except Exception as exc:
        entry.update(_error(exc))


def _walk_download(source: str, target: Path, verify: bool, files: list[dict], planned: list, info=None) -> None:
    entry = {"server_path": str(target), "windows_path": source}
    files.append(entry)
    try:
        info = info or _rpc("fs_stat", {"path": source, "hash": False})
        if info.get("exists") is False:
            raise FileNotFoundError("Windows source does not exist")
        if info.get("type") == "file":
            if type(info.get("size")) is not int or info["size"] < 0:
                raise BridgeError("Worker returned invalid file size")
            planned.append((target, source, entry, info))
            return
        if info.get("type") != "dir":
            raise ValueError("Only regular files and directories may be transferred")
        planned.append((target, source, entry, {"type": "dir", "size": 0}))
        listing = _rpc("fs_list", {"path": source}).get("entries")
        if not isinstance(listing, list):
            raise BridgeError("Worker returned an invalid directory listing")
        seen = set()
        for child in listing:
            try:
                if not isinstance(child, dict):
                    raise ValueError("Invalid directory entry")
                name = _windows_name(child.get("name"))
                if name.casefold() in seen:
                    raise ValueError("Duplicate directory entry")
                seen.add(name.casefold())
                remote = ntpath.join(source, name)
                if ntpath.normcase(_windows_path(child.get("path"))) != ntpath.normcase(remote):
                    raise ValueError("Worker entry path does not match its parent and name")
                if child.get("type") not in ("dir", "file"):
                    raise ValueError("Windows links/reparse points and special files are forbidden")
            except (ValueError, TypeError) as exc:
                files.append({"server_path": str(target), "windows_path": source, **_error(exc)})
                continue
            _walk_download(remote, target / name, verify, files, planned, child)
    except Exception as exc:
        entry.update(_error(exc))


def _publish_download(target: Path, result: dict, verify: bool) -> dict:
    temporary = None
    try:
        size = result.get("size")
        if type(size) is not int or not 0 <= size <= BULK_MAX_BYTES:
            raise BridgeError("Invalid bounded read size")
        encoded = result.get("data")
        if not isinstance(encoded, str) or len(encoded) > 4 * ((BULK_MAX_BYTES + 2) // 3):
            raise BridgeError("Invalid bounded read data")
        data = base64.b64decode(encoded, validate=True)
        if len(data) != size:
            raise BridgeError("Read size check failed")
        digest = None
        _check_local(target, missing_ok=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        _check_local(target.parent)
        descriptor, temporary = tempfile.mkstemp(prefix="." + target.name + ".bridge-", dir=target.parent)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if verify:
            with open(temporary, "rb") as staged:
                digest = hashlib.file_digest(staged, "sha256").hexdigest()
            if result.get("verified") is not True or result.get("sha256") != digest:
                raise BridgeError("Download SHA-256 verification failed")
        _check_local(target.parent)
        _check_local(target, missing_ok=True)
        os.replace(temporary, target)
        temporary = None
        return {"status": "success", "size": size, "verified": verify, "publication_state": "published",
                **({"sha256": digest} if verify else {})}
    except Exception as exc:
        return {**_error(exc), "verified": False, "publication_state": "not_published"}
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _run_planned(planned: list, verify: bool, direction: str) -> None:
    batch, raw_size = [], 0

    def flush():
        nonlocal batch, raw_size
        if not batch:
            return
        selected, batch, raw_size = batch, [], 0
        if direction == "upload":
            stable = []
            for plan, payload in selected:
                local, _, row, initial = plan
                try:
                    current = _check_local(local)
                    if payload["type"] == "file" and not _same_file(initial, current):
                        raise ValueError("Upload source changed before publication")
                    stable.append((plan, payload))
                except Exception as exc:
                    row.update(_error(exc), verified=False, publication_state="not_published")
            selected = stable
            if not selected:
                return
        try:
            if direction == "upload":
                response = _rpc("fs_write_many", {"entries": [part[1] for part in selected], "verify": verify})
            else:
                response = _rpc("fs_read_many", {"paths": [part[1]["path"] for part in selected], "verify": verify})
            entries = response.get("entries")
            if not isinstance(entries, list) or len(entries) != len(selected):
                raise BridgeError("Invalid batch response; request outcome unknown", unknown=direction == "upload")
            # Validate the complete response mapping before associating any result.
            for (_, payload), result in zip(selected, entries):
                if not isinstance(result, dict) or result.get("path") != payload["path"]:
                    raise BridgeError("Invalid batch response mapping", unknown=direction == "upload")
            for ((target, source, row, _), payload), result in zip(selected, entries):
                if result.get("status") != "success":
                    row.update(status="error", error=result.get("error", "Worker rejected transfer"),
                               verified=False, publication_state=result.get("publication_state", "not_published"))
                elif direction == "download":
                    if result.get("fallback") or result.get("deferred"):
                        # Read-only fallback is safe; no uncertain mutation is replayed.
                        row.update(_download_file(source, target, verify))
                    else:
                        row.update(_publish_download(target, result, verify))
                else:
                    if payload["type"] == "file" and (result.get("publication_state") != "published" or
                            result.get("size") != payload["size"] or
                            (verify and (result.get("verified") is not True or result.get("sha256") != payload["sha256"]))):
                        row.update(status="unknown", error="Publication could not be confirmed", verified=False,
                                   publication_state="unknown")
                    else:
                        row.update({k: v for k, v in result.items() if k not in ("path", "data", "sha256")})
                        row["verified"] = verify if payload["type"] == "file" else False
                        if verify and payload["type"] == "file":
                            row["sha256"] = result["sha256"]
        except Exception as exc:
            for (target, source, row, _), payload in selected:
                row.update(_error(exc), verified=False,
                           publication_state="unknown" if direction == "upload" and isinstance(exc, BridgeError) and exc.unknown else "not_published")

    for plan in planned:
        target, source, row, info = plan
        try:
            size = info.st_size if direction == "upload" else info["size"]
            is_dir = stat.S_ISDIR(info.st_mode) if direction == "upload" else info.get("type") == "dir"
            if direction == "download" and is_dir:
                _check_local(target, missing_ok=True)
                target.mkdir(parents=True, exist_ok=True)
                _check_local(target)
                row.update(status="success", type="dir", verified=False)
                continue
            if direction == "download" and "_prefetched" in info:
                row.update(_publish_download(target, info["_prefetched"], verify))
                continue
            if size > BULK_MAX_BYTES and not is_dir:
                flush()
                row.update(_upload_file(target, source, verify) if direction == "upload" else _download_file(source, target, verify))
                continue
            if len(source) > 4096:
                raise ValueError("Path exceeds bounded transfer limit")
            if batch and (len(batch) >= BULK_MAX_ENTRIES or raw_size + (0 if is_dir else size) > BULK_MAX_BYTES):
                flush()
            payload = {"path": source}
            if direction == "upload":
                if is_dir:
                    payload["type"] = "dir"
                else:
                    descriptor = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
                    with os.fdopen(descriptor, "rb") as stream:
                        opened = os.fstat(stream.fileno())
                        if not _same_file(info, opened):
                            raise ValueError("Upload source changed before opening")
                        checksum = hashlib.file_digest(stream, "sha256").hexdigest() if verify else None
                        stream.seek(0)
                        data = stream.read(size + 1)
                        if len(data) != size or not _same_file(opened, os.fstat(stream.fileno())) or not _same_file(info, _check_local(target)):
                            raise ValueError("Upload source changed during read")
                    payload.update(type="file", size=size, data=base64.b64encode(data).decode("ascii"))
                    if verify:
                        payload["sha256"] = checksum
            batch.append((plan, payload))
            raw_size += 0 if is_dir else size
        except Exception as exc:
            row.update(_error(exc), verified=False, publication_state="not_published")
    flush()


def _transfer(items: list[TransferItem], verify: bool, direction: str) -> dict:
    if not isinstance(items, list) or type(verify) is not bool:
        return {"ok": False, "error": "items must be a list and verify must be boolean", "items": []}
    results, planned, roots = [], [], []
    for mapping in items:
        item = {"files": []}
        try:
            if not isinstance(mapping, dict):
                raise ValueError("Each mapping must contain server_path and windows_path")
            item.update(server_path=mapping.get("server_path"), windows_path=mapping.get("windows_path"))
            local = _server_path(mapping.get("server_path"))
            remote = _windows_path(mapping.get("windows_path"))
            if direction == "upload":
                _walk_upload(local, remote, verify, item["files"], planned)
            else:
                roots.append((local, remote, item))
        except Exception as exc:
            item.update(_error(exc))
        results.append(item)
    # Root small files are fetched directly together, avoiding one stat RPC per
    # mapping. Directory payloads contain metadata only; their children are planned.
    for start in range(0, len(roots), BULK_MAX_ENTRIES):
        group = roots[start:start + BULK_MAX_ENTRIES]
        try:
            response = _rpc("fs_read_many", {"paths": [source for _, source, _ in group], "verify": verify})
            entries = response.get("entries")
            if not isinstance(entries, list) or len(entries) != len(group) or any(
                    not isinstance(result, dict) or result.get("path") != source
                    for (_, source, _), result in zip(group, entries)):
                raise BridgeError("Invalid bulk root read response")
            for (target, source, item), result in zip(group, entries):
                if result.get("status") != "success":
                    item["files"].append({"server_path": str(target), "windows_path": source,
                                          "status": "error", "error": result.get("error", "Read source failed"),
                                          "verified": False, "publication_state": "not_published"})
                elif result.get("type") == "dir" or result.get("fallback") or result.get("deferred"):
                    _walk_download(source, target, verify, item["files"], planned, result)
                elif result.get("type") == "file":
                    row = {"server_path": str(target), "windows_path": source}
                    item["files"].append(row)
                    planned.append((target, source, row, {**result, "_prefetched": result}))
                else:
                    raise BridgeError("Invalid bulk root type")
        except Exception as exc:
            for target, source, item in group:
                if not item["files"]:
                    item["files"].append({"server_path": str(target), "windows_path": source,
                                          **_error(exc), "verified": False, "publication_state": "not_published"})
    planned = [plan for plan in planned if plan[2].get("status") != "error"]
    if direction == "download":
        # Server destinations are case sensitive. Compare normalized Path parts,
        # including duplicates and file ancestors across roots and nested entries.
        by_key = {}
        for plan in planned:
            by_key.setdefault(plan[0].parts, []).append(plan)
        blocked = {key for key, plans in by_key.items() if len(plans) > 1}
        duplicate_roots = set(blocked)
        file_keys = {key for key, plans in by_key.items() if any(plan[3].get("type") == "file" for plan in plans)}
        for key in by_key:
            for length in range(1, len(key)):
                parent = key[:length]
                if parent in file_keys:
                    blocked.update((key, parent))
                if parent in duplicate_roots:
                    blocked.add(key)
        accepted = []
        for plan in planned:
            if plan[0].parts in blocked:
                plan[2].update(status="error", error="Conflicting server destination paths", verified=False,
                               publication_state="not_published")
            else:
                accepted.append(plan)
        planned = accepted
    if direction == "upload":
        # Windows destinations are case insensitive. Reject aliases globally,
        # including cross-mapping file/directory ancestor collisions.
        by_key = {}
        for plan in planned:
            by_key.setdefault(ntpath.normcase(plan[1]).casefold(), []).append(plan)
        blocked = {key for key, plans in by_key.items() if len(plans) > 1}
        duplicate_roots = set(blocked)
        file_keys = {key for key, plans in by_key.items() if any(stat.S_ISREG(plan[3].st_mode) for plan in plans)}
        for key in by_key:
            parent = ntpath.dirname(key)
            while parent and parent != key:
                if parent in file_keys:
                    blocked.update((key, parent))
                if parent in duplicate_roots:
                    blocked.add(key)
                grandparent = ntpath.dirname(parent)
                if grandparent == parent:
                    break
                parent = grandparent
        accepted = []
        for plan in planned:
            if ntpath.normcase(plan[1]).casefold() in blocked:
                plan[2].update(status="error", error="Conflicting Windows destination paths", verified=False,
                               publication_state="not_published")
            else:
                accepted.append(plan)
        planned = accepted
    _run_planned(planned, verify, direction)
    for item in results:
        if "status" not in item:
            states = {entry["status"] for entry in item["files"]}
            item["status"] = "unknown" if "unknown" in states else "error" if "error" in states else "success"
    return {"ok": all(item["status"] == "success" for item in results), "direction": direction, "items": results}


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False)


def _proxy(method: str, params: dict, *, timeout: float = 60) -> str:
    try:
        return _json(_rpc(method, params, timeout=timeout))
    except Exception as exc:
        if isinstance(exc, BridgeError) and exc.details:
            result = dict(exc.details)
            if method == "execute_command":
                # A failed HTTP status alone does not prove whether a command
                # started; only the worker can explicitly establish that.
                if result.get("execution_state") not in ("completed", "not_started", "unknown"):
                    result["execution_state"] = "unknown"
                for key, value in (("stdout", ""), ("stderr", ""), ("exit_code", None), ("truncated", False)):
                    result.setdefault(key, value)
            return _json(result)
        result = {"error": str(exc)}
        if method == "execute_command":
            result.update(stdout="", stderr="", exit_code=None, truncated=False,
                          execution_state="unknown" if isinstance(exc, BridgeError) and exc.unknown else "not_started")
        elif isinstance(exc, BridgeError) and exc.unknown:
            result["request_state"] = "unknown"
        return _json(result)


def _environment(env: dict[str, str]) -> dict[str, str]:
    if not isinstance(env, dict) or any(
            not isinstance(k, str) or not k or "=" in k or "\0" in k or
            not isinstance(v, str) or "\0" in v for k, v in env.items()):
        raise ValueError("env must map environment variable names to strings without NUL")
    return env


def _working_directory(working_dir: str | None) -> str | None:
    selected = working_dir if working_dir is not None else os.environ.get("WINDOWS_BRIDGE_WORKSPACE")
    return _windows_path(selected) if selected is not None else None


def _task_identifier(task_id: str) -> str:
    if not isinstance(task_id, str) or not task_id or "\0" in task_id:
        raise ValueError("task_id must be a nonempty string without NUL")
    return task_id


def execute_command(command: str, working_dir: str | None = None,
                    timeout: float = 60, max_output_chars: int = 200000,
                    env: dict[str, str] | None = None) -> str:
    """Run Windows PowerShell with bounded output and optional child-only environment.

    working_dir must be absolute Windows; omission uses configured workspace.
    Timeout/disconnect may leave it running: outcome is unknown, never auto-retry.
    """
    try:
        if not isinstance(command, str) or not command or "\0" in command:
            raise ValueError("command must be nonempty without NUL")
        if isinstance(timeout, bool) or not isinstance(timeout, (float, int)) or not math.isfinite(timeout) or not 0 < timeout <= 86400:
            raise ValueError("timeout must be in (0, 86400]")
        if type(max_output_chars) is not int or not 0 <= max_output_chars <= 10000000:
            raise ValueError("max_output_chars must be in [0, 10000000]")
        params = {"command": command, "timeout": timeout, "max_output_chars": max_output_chars}
        selected = _working_directory(working_dir)
        if selected is not None:
            params["working_dir"] = selected
        if env is not None:
            params["env"] = _environment(env)
    except ValueError as exc:
        return _json({"error": str(exc), "execution_state": "not_started", "stdout": "", "stderr": "", "exit_code": None, "truncated": False})
    return _proxy("execute_command", params, timeout=timeout + 10)


def start_task(program: str, args: list[str] | None = None,
               working_dir: str | None = None, env: dict[str, str] | None = None) -> str:
    """Start a tracked background executable and return task_id and log_path.

    program is absolute Windows; args are literal argv, never shell text.
    Omitted cwd uses configured workspace; env affects this child only.
    Poll check_status/read_log, stop with stop_task. Unknown launch: never auto-retry.
    """
    try:
        params = {"program": _windows_path(program)}
        if args is not None:
            if not isinstance(args, list) or any(not isinstance(v, str) or "\0" in v for v in args):
                raise ValueError("args must be a list of strings without NUL")
            params["args"] = args
        selected = _working_directory(working_dir)
        if selected is not None:
            params["working_dir"] = selected
        if env is not None:
            params["env"] = _environment(env)
        return _proxy("start_task", params)
    except ValueError as exc:
        return _json({"error": str(exc)})


def check_status(task_id: str | None = None, details: bool = False) -> str:
    """Inspect one task directly, or compact resources, running tasks and 5 recent completions.

    details=true adds bounded machine/process details; an unknown task_id is an error.
    """
    try:
        if type(details) is not bool:
            raise ValueError("details must be boolean")
        params = {"details": details}
        if task_id is not None:
            params["task_id"] = _task_identifier(task_id)
        return _proxy("check_status", params)
    except ValueError as exc:
        return _json({"error": str(exc)})


def read_log(task_id: str, lines: int = 50) -> str:
    """Read a bounded tracked task log tail; unknown task_id is an error.

    Use the task_id returned by start_task; lines=0 returns no log lines.
    """
    try:
        if type(lines) is not int or lines < 0:
            raise ValueError("lines must be a nonnegative integer")
        return _proxy("read_log", {"task_id": _task_identifier(task_id), "lines": lines})
    except ValueError as exc:
        return _json({"error": str(exc)})


def stop_task(task_id: str) -> str:
    """Stop a tracked task and its process tree, then verify exit.

    Unknown task_id is an error. A disconnected stop has unknown outcome; inspect status.
    """
    try:
        return _proxy("stop_task", {"task_id": _task_identifier(task_id)})
    except ValueError as exc:
        return _json({"ok": False, "error": str(exc)})


def list_dir(dir_path: str | None = None) -> str:
    """List Windows directory entries including hidden files; omission uses workspace.

    dir_path must be absolute Windows. Returns entry metadata without disk statistics.
    """
    try:
        selected = _working_directory(dir_path)
        return _proxy("list_dir", {"dir_path": selected} if selected is not None else {})
    except ValueError as exc:
        return _json({"error": str(exc)})


def upload(items: list[TransferItem], verify: bool = True) -> str:
    """Upload one or more file/directory mappings recursively, preserving empty dirs.

    server_path: absolute MCP-host POSIX source; windows_path: absolute Windows target.
    Research tasks MUST use verify=true; ordinary transfers may use false.
    Both retain size/stable-source checks and atomic file publication; inspect per-file
    results. Unknown publication is never retried automatically.
    """
    return _json(_transfer(items, verify, "upload"))


def download(items: list[TransferItem], verify: bool = True) -> str:
    """Download one or more file/directory mappings recursively, preserving empty dirs.

    windows_path: absolute Windows source; server_path: absolute MCP-host POSIX target.
    Research tasks MUST use verify=true; ordinary transfers may use false.
    Both retain size/stable-source checks and atomic file publication; inspect per-file
    results. Unknown publication is never retried automatically.
    """
    return _json(_transfer(items, verify, "download"))





def legacy_server():
    """Construct the original command-line interface only on explicit legacy use."""
    server = routing.RoutedMCP("local-pc")
    for fn in (execute_command, start_task, check_status, read_log, stop_task, list_dir, upload, download):
        server.tool()(fn)
    return server


if __name__ == "__main__":
    legacy_server().run(transport="stdio")
