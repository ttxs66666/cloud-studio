"""Internal binary transport for existing bridge file-transfer operations.

No endpoint publishes a destination. Uploads append to an already opened,
owned temporary file; the existing fs_commit/fs_abort RPCs retain control.
"""
from __future__ import annotations

import json
import os
import re
import stat
from contextlib import nullcontext

BLOCK_SIZE = 256 * 1024


def _content_length(handler, error_type):
    lengths = handler.headers.get_all("Content-Length", [])
    if (len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0])
            or handler.headers.get_all("Transfer-Encoding", [])):
        raise error_type("One Content-Length is required; transfer encoding is unsupported")
    return int(lengths[0])


def _running(worker, error_type):
    with worker.lock:
        if worker.closed:
            raise error_type("Worker is shutting down", 503)
        if hasattr(worker, '_assert_request_active'):
            worker._assert_request_active()


def _operation(worker):
    return worker.control_operation() if hasattr(worker, 'control_operation') else nullcontext()


def _commit(worker):
    return worker.mutation_commit() if hasattr(worker, 'mutation_commit') else nullcontext()


def _read(handler, length, checked_path, error_type, max_metadata, response):
    if length > max_metadata:
        raise error_type("Request exceeds 8 MiB", 413)
    body = handler.rfile.read(length)
    if len(body) != length:
        raise error_type("Incomplete request body")
    request = json.loads(body.decode("utf-8"), parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Invalid numeric constant")))
    if not isinstance(request, dict) or set(request) != {"path"}:
        raise error_type("Expected path JSON object")
    worker = handler.server.worker
    _running(worker, error_type)
    path = checked_path(request["path"], existing=True)
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise error_type("Path is not a regular file")
    with open(path, "rb") as source:
        info = os.fstat(source.fileno())
        # Validate the opened object before sending successful binary headers.
        checked_path(path, existing=True)
        current = os.lstat(path)
        if (not stat.S_ISREG(info.st_mode) or
                (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)):
            raise error_type("Source changed while opening", 409)
        with _operation(worker):
            _running(worker, error_type)
            response["started"] = True
            handler.send_response(200)
            handler.send_header("Content-Type", "application/octet-stream")
            handler.send_header("Content-Length", str(info.st_size))
            handler.send_header("Connection", "close")
            handler.end_headers()
        remaining = info.st_size
        while remaining:
            with _operation(worker):
                _running(worker, error_type)
                block = source.read(min(BLOCK_SIZE, remaining))
                if not block:
                    raise error_type("Source became shorter during streaming", 409)
                handler.wfile.write(block)
                remaining -= len(block)


def _write(handler, length, error_type):
    worker = handler.server.worker
    _running(worker, error_type)
    identifiers = handler.headers.get_all("X-Bridge-Transfer-ID", [])
    if len(identifiers) != 1 or not identifiers[0]:
        raise error_type("One X-Bridge-Transfer-ID is required")
    # Every short critical section uses operation -> transfer lock order.
    # Never hold either lock while waiting for network input.
    with _operation(worker):
        transfer = worker._transfer(identifiers[0])
        with transfer["lock"], _commit(worker):
            _running(worker, error_type)
            if transfer["stream"].closed or transfer.get('streaming'):
                raise error_type("Transfer is closed or already streaming", 409)
            worker._owned_temp(transfer)
            if transfer["size"] != 0:
                raise error_type("Streaming upload requires an empty transfer", 409)
            modes = handler.headers.get_all("X-Bridge-Checksum-Mode", [])
            if modes:
                if modes != ["endpoint"] or not transfer["verify"]:
                    raise error_type("Invalid endpoint checksum mode")
                worker._endpoint_checksum(transfer)
            elif transfer["verify"] and transfer["digest"] is None:
                worker._legacy_checksum(transfer)
            transfer['streaming'] = True
    try:
        remaining = length
        while remaining:
            _running(worker, error_type)
            block = handler.rfile.read(min(BLOCK_SIZE, remaining))
            if not block:
                raise error_type("Incomplete request body")
            with _operation(worker):
                with transfer['lock'], _commit(worker):
                    _running(worker, error_type)
                    if transfer['stream'].closed:
                        raise error_type('Transfer is closed',409)
                    if transfer["stream"].write(block) != len(block):
                        raise OSError("Incomplete temporary file write")
                    if transfer["digest"] is not None:
                        transfer["digest"].update(block)
                    transfer["size"] += len(block)
            remaining -= len(block)
        _running(worker, error_type)
        return {"bytes": length, "offset": transfer["size"]}
    finally:
        with transfer['lock']:
            transfer['streaming'] = False


def handle(handler, *, checked_path, error_type, max_metadata):
    """Handle an authenticated streaming endpoint, or leave ordinary RPC alone."""
    if handler.path not in ("/stream/read", "/stream/write"):
        return False
    handler.close_connection = True
    response = {"started": False}
    try:
        length = _content_length(handler, error_type)
        if handler.path == "/stream/read":
            _read(handler, length, checked_path, error_type, max_metadata, response)
        else:
            result = _write(handler, length, error_type)
            response["started"] = True
            handler.respond(200, result)
    except Exception as exc:
        # Never append JSON to a binary response, or attempt a second response
        # after a disconnected peer interrupted a successful upload response.
        if not response["started"]:
            if isinstance(exc, error_type):
                status, message = exc.status, str(exc)
            elif isinstance(exc, (ValueError, UnicodeError)):
                status, message = 400, "Invalid JSON or parameter: " + str(exc)[:300]
            elif isinstance(exc, OSError):
                status, message = 400, str(exc)[:1000]
            else:
                status, message = 500, "Internal worker error"
            try:
                handler.respond(status, {"error": message})
            except OSError:
                pass  # Peer closed: retained upload remains explicitly abortable.
    return True
