"""Binary file transport over the existing authenticated loopback channel.

One request carries a whole file, using bounded buffers and an idle timeout.
There is no retry, redirect, compression, automatic commit or whole-file buffer.
The caller owns source stability checks, temporary files and final publication.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import time
import urllib.parse
import control_auth


BUFFER_SIZE = 256 * 1024
MAX_REPLY = 8 * 1024 * 1024


class StreamError(Exception):
    def __init__(self, message, *, unknown=False, details=None):
        super().__init__(message)
        self.unknown = unknown
        self.details = details or {}


def _connection(origin, timeout):
    # origin has already passed vps_mcp._configuration's loopback-only check.
    parts = urllib.parse.urlsplit(origin)
    return http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)


def _length(response):
    values = response.headers.get_all("Content-Length", [])
    if (len(values) != 1 or not re.fullmatch(r"[0-9]+", values[0])
            or response.headers.get_all("Transfer-Encoding", [])):
        raise StreamError("Invalid binary transport response framing", unknown=True)
    return int(values[0])


def _json_reply(response, timeout):
    size = _length(response)
    if size > MAX_REPLY:
        raise StreamError("Worker response exceeds the protocol limit", unknown=True)
    pieces, remaining = [], size
    deadline = time.monotonic() + timeout
    while remaining:
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise StreamError("Worker response timed out", unknown=True)
        # HTTP/1.0 may detach the socket from HTTPConnection at getresponse().
        raw = getattr(getattr(response, "fp", None), "raw", None)
        sock = getattr(raw, "_sock", None)
        if sock is not None:
            sock.settimeout(budget)
        piece = response.read1(min(BUFFER_SIZE, remaining))
        if not piece:
            raise StreamError("Worker returned an incomplete response", unknown=True)
        pieces.append(piece)
        remaining -= len(piece)
    try:
        result = json.loads(b"".join(pieces))
    except (ValueError, UnicodeError):
        raise StreamError("Worker returned invalid JSON", unknown=True) from None
    if not isinstance(result, dict):
        raise StreamError("Worker returned a non-object response", unknown=True)
    if response.status != 200 or "error" in result:
        raise StreamError(str(result.get("error", "Worker rejected binary transfer")),
                          unknown=bool(result.get("unknown", False)), details=result)
    return result


def download(origin, token, source, size, sink, digest=None, *, timeout=120, epoch, validate,
             prefer_route=None, meta=None):
    """Write a raw response into the caller's unpublished file; return byte count."""
    validate()
    connection = _connection(origin, timeout)
    try:
        metadata = json.dumps({"path": source}, ensure_ascii=False).encode("utf-8")
        req_headers = {
            "Authorization": "Bearer " + token,
            "X-Orca-PC-Epoch": epoch,
            "X-Orca-Client": os.environ.get("ORCA_LOCAL_CONTEXT", "{}"),
            "X-Orca-Control": control_auth.proof(),
            "Content-Type": "application/json",
            "Content-Length": str(len(metadata)),
            "Connection": "close",
        }
        if prefer_route == "direct":
            req_headers["X-Orca-Route-Prefer"] = "direct"
        connection.request("POST", "/stream/read", body=metadata, headers=req_headers)
        with connection.getresponse() as response:
            if isinstance(meta, dict):
                used = response.headers.get("X-Orca-Route-Used")
                if used:
                    meta["route_used"] = used
            if response.status != 200:
                _json_reply(response, timeout)
                raise StreamError("Worker rejected binary read")
            if _length(response) != size:
                raise StreamError("Binary source size changed before transfer")
            if response.headers.get_content_type() != "application/octet-stream":
                raise StreamError("Worker returned an invalid binary content type")
            received = 0
            while received < size:
                chunk = response.read1(min(BUFFER_SIZE, size - received))
                if not chunk:
                    raise StreamError("Binary read ended before the complete file arrived", unknown=True)
                sink.write(chunk)
                if digest is not None:
                    digest.update(chunk)
                received += len(chunk)
            validate()
            return received
    except StreamError:
        raise
    except Exception:
        # Do not expose credentials, headers, addresses or arbitrary OS errors.
        raise StreamError("Binary read failed or timed out", unknown=True) from None
    finally:
        connection.close()


def upload(origin, token, transfer_id, source, size, digest=None, *, timeout=120, checksum_mode=None,
           epoch, validate, prefer_route=None, meta=None):
    """Stream a file into an existing staged transfer; never publish/commit it."""
    validate()
    connection = _connection(origin, timeout)
    try:
        connection.putrequest("POST", "/stream/write")
        connection.putheader("Authorization", "Bearer " + token)
        connection.putheader("X-Orca-PC-Epoch", epoch)
        connection.putheader("X-Orca-Client", os.environ.get("ORCA_LOCAL_CONTEXT", "{}"))
        connection.putheader("X-Orca-Control", control_auth.proof())
        connection.putheader("Content-Type", "application/octet-stream")
        connection.putheader("Content-Length", str(size))
        connection.putheader("X-Bridge-Transfer-ID", transfer_id)
        if checksum_mode is not None:
            connection.putheader("X-Bridge-Checksum-Mode", checksum_mode)
        if prefer_route == "direct":
            connection.putheader("X-Orca-Route-Prefer", "direct")
        connection.putheader("Connection", "close")
        connection.endheaders()
        sent = 0
        while sent < size:
            chunk = source.read(min(BUFFER_SIZE, size - sent))
            if not chunk:
                raise StreamError("Upload source became shorter during transfer")
            connection.send(chunk)
            if digest is not None:
                digest.update(chunk)
            sent += len(chunk)
        with connection.getresponse() as response:
            if isinstance(meta, dict):
                used = response.headers.get("X-Orca-Route-Used")
                if used:
                    meta["route_used"] = used
            result = _json_reply(response, timeout)
        if (type(result.get("bytes")) is not int or result["bytes"] != size
                or type(result.get("offset")) is not int or result["offset"] != size):
            raise StreamError("Worker acknowledged an incorrect binary transfer size", unknown=True)
        validate()
        return sent
    except StreamError:
        raise
    except Exception:
        raise StreamError("Binary write failed or timed out; staged transfer may be incomplete", unknown=True) from None
    finally:
        connection.close()
