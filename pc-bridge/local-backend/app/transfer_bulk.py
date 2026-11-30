"""Bounded small-file RPCs, with no archives and per-file atomic publication.

Worker wrappers pass checked_path=checked_path (the worker's existing validator).
Register fs_write_many and fs_read_many; wrappers delegate to write_many/read_many.
No caller may automatically replay an uncertain write_many request.
"""
from __future__ import annotations

import base64
import hashlib
import ntpath
import os
import re
import stat

MAX_ENTRIES = 128
MAX_RAW = 1024 * 1024
MAX_PATH = 4096


def _validate_batch(entries, verify):
    if type(verify) is not bool or not isinstance(entries, list) or not 1 <= len(entries) <= MAX_ENTRIES:
        raise ValueError("Batch requires 1..128 entries and boolean verify")


def _path(value, checked_path, *, existing=False):
    if not isinstance(value, str) or len(value) > MAX_PATH:
        raise ValueError("Path exceeds bounded transfer limit")
    return checked_path(value, existing=existing)


def write_many(worker, entries, verify=True, *, checked_path):
    """One bounded request; validate all payloads before any publication."""
    _validate_batch(entries, verify)
    prepared, total = [], 0
    # Structural/bounds errors reject the whole batch before filesystem changes.
    for entry in entries:
        try:
            if not isinstance(entry, dict):
                raise ValueError("Each entry must be an object")
            path = _path(entry.get("path"), checked_path)
            kind = entry.get("type")
            if kind == "dir":
                prepared.append((path, kind, None, None))
                continue
            if kind != "file" or type(entry.get("size")) is not int or not 0 <= entry["size"] <= MAX_RAW:
                raise ValueError("Invalid bounded file size/type")
            encoded = entry.get("data")
            if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_RAW + 2) // 3):
                raise ValueError("Invalid bounded base64 data")
            data = base64.b64decode(encoded, validate=True)
            if len(data) != entry["size"]:
                raise ValueError("File size mismatch; destination preserved")
            total += len(data)
            if total > MAX_RAW:
                raise ValueError("Batch exceeds 1 MiB decoded data")
            digest = entry.get("sha256")
            if verify and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)):
                raise ValueError("SHA-256 mismatch; destination preserved")
            prepared.append((path, kind, data, digest))
        except Exception as exc:
            prepared.append((entry.get("path") if isinstance(entry, dict) else None, "error", str(exc), None))
    if total > MAX_RAW:
        raise ValueError("Batch exceeds 1 MiB decoded data")
    results = []
    for path, kind, data, digest in prepared:
        row = {"path": path, "verified": False, "publication_state": "not_published"}
        transfer_id = None
        try:
            if kind == "error":
                raise ValueError(data)
            if kind == "dir":
                worker.fs_mkdir(path)
                row.update(status="success", type="dir")
            else:
                worker.fs_mkdir(ntpath.dirname(path))
                transfer_id = worker.fs_open_write(path, verify=verify)["transfer_id"]
                if verify:
                    worker._endpoint_checksum(worker._transfer(transfer_id))
                if data:
                    acknowledged = worker.fs_write_chunk(transfer_id, 0, base64.b64encode(data).decode("ascii"))
                    if acknowledged.get("bytes") != len(data) or acknowledged.get("offset") != len(data):
                        raise ValueError("Incorrect write acknowledgement")
                params = {"transfer_id": transfer_id, "expected_size": len(data), "verify": verify}
                if verify:
                    params["sha256"] = digest
                committed = worker.fs_commit(**params)
                transfer_id = None
                row.update(status="success", type="file", size=committed["size"], verified=verify,
                           publication_state="published")
                if verify:
                    row["sha256"] = committed["sha256"]
        except Exception as exc:
            if transfer_id is not None:
                try:
                    worker.fs_abort(transfer_id)
                except Exception:
                    pass
            row.update(status="error", error=str(exc))
        results.append(row)
    return {"entries": results}


def _same(before, after):
    return (before.st_size, before.st_mtime_ns, before.st_dev, before.st_ino) == (
        after.st_size, after.st_mtime_ns, after.st_dev, after.st_ino)


def read_many(worker, paths, verify=True, *, checked_path):
    """Read bounded stable files; large/budget-deferred entries carry no bytes."""
    _validate_batch(paths, verify)
    total, results = 0, []
    for value in paths:
        row = {"path": value, "verified": False}
        try:
            path = _path(value, checked_path, existing=True)
            initial = os.lstat(path)
            if stat.S_ISDIR(initial.st_mode):
                row.update(status="success", type="dir")
                results.append(row)
                continue
            if not stat.S_ISREG(initial.st_mode):
                raise ValueError("Read source must be a regular file or directory")
            row.update(type="file", size=initial.st_size)
            if initial.st_size > MAX_RAW:
                row.update(status="success", fallback=True)
            elif total + initial.st_size > MAX_RAW:
                row.update(status="success", deferred=True)
            else:
                descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
                with os.fdopen(descriptor, "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if not _same(initial, opened):
                        raise ValueError("Source changed before opening")
                    digest = hashlib.file_digest(stream, "sha256").hexdigest() if verify else None
                    stream.seek(0)
                    data = stream.read(initial.st_size + 1)
                    if len(data) != initial.st_size or not _same(opened, os.fstat(stream.fileno())):
                        raise ValueError("Source changed during read")
                final = os.lstat(_path(path, checked_path, existing=True))
                if not _same(initial, final):
                    raise ValueError("Source changed during read")
                total += len(data)
                row.update(status="success", data=base64.b64encode(data).decode("ascii"), verified=verify)
                if verify:
                    row["sha256"] = digest
        except Exception as exc:
            row.update(status="error", error=str(exc))
        results.append(row)
    return {"entries": results}
