"""Versioned, bounded PC-channel wire helpers. No network side effects on import."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import struct
import uuid

PROTOCOL = 1
PROTOCOL_V2 = 2
SUPPORTED_PROTOCOLS = (PROTOCOL, PROTOCOL_V2)

MAX_FRAME = 24 * 1024 * 1024
CHUNK_SIZE = 256 * 1024
MAX_CONCURRENT = 8
IDLE_TIMEOUT = 90
STREAM_MAX_BYTES = 1024 * 1024 * 1024

BIN_REQUEST_CHUNK = 1
BIN_RESPONSE_CHUNK = 2
_BIN_HEADER = struct.Struct("!B16sII")

ALLOWED_PATHS = {"/rpc": "POST", "/stream/read": "POST", "/stream/write": "POST", "/health": "GET"}
# An allowlist also excludes hop-by-hop headers nominated by Connection.
ALLOWED_HEADERS = {"content-type", "content-length", "x-orca-client", "x-orca-control",
                   "x-bridge-transfer-id", "x-bridge-checksum-mode"}


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def token() -> str:
    return secrets.token_urlsafe(32)


def headers(values) -> dict[str, str]:
    if not hasattr(values, "items"):
        raise ValueError("Invalid channel headers")
    result = {}
    nominated = set()
    for key, value in values.items():
        if key.lower() == "connection" and isinstance(value, str):
            nominated.update(part.strip().lower() for part in value.split(","))
    for key, value in values.items():
        key = key.lower()
        if key in ALLOWED_HEADERS and key not in nominated and isinstance(value, str) and len(value) <= 16384 and not any(c in value for c in "\r\n\x00"):
            result[key] = value
    return result


def encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def decode(data: str) -> bytes:
    if not isinstance(data, str) or len(data) > ((CHUNK_SIZE + 2) // 3) * 4:
        raise ValueError("Invalid channel chunk")
    result = base64.b64decode(data, validate=True)
    if len(result) > CHUNK_SIZE:
        raise ValueError("Channel chunk exceeds limit")
    return result


def pack_binary_chunk(kind_code: int, request_id: str, epoch: int, seq: int, data: bytes) -> bytes:
    if kind_code not in (BIN_REQUEST_CHUNK, BIN_RESPONSE_CHUNK):
        raise ValueError("Invalid binary chunk kind")
    if len(data) > CHUNK_SIZE:
        raise ValueError("Binary chunk exceeds limit")
    return _BIN_HEADER.pack(kind_code, uuid.UUID(hex=request_id).bytes, epoch, seq) + data


def unpack_binary_chunk(raw: bytes) -> tuple[int, str, int, int, bytes]:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < _BIN_HEADER.size:
        raise ValueError("Truncated binary chunk")
    kind_code, req_bytes, epoch, seq = _BIN_HEADER.unpack_from(raw, 0)
    if kind_code not in (BIN_REQUEST_CHUNK, BIN_RESPONSE_CHUNK):
        raise ValueError("Invalid binary chunk kind")
    payload = bytes(raw[_BIN_HEADER.size:])
    if len(payload) > CHUNK_SIZE:
        raise ValueError("Binary chunk exceeds limit")
    return kind_code, uuid.UUID(bytes=req_bytes).hex, epoch, seq, payload


def atomic_json(path: Path, value, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
        if os.name != "nt":
            os.chmod(path, mode)
    finally:
        pending.unlink(missing_ok=True)


async def send(ws, kind, request_id=None, epoch=None, *, protocol=PROTOCOL, **fields):
    value = {"v": protocol, "type": kind, **fields}
    if request_id is not None:
        value["id"] = request_id
    if epoch is not None:
        value["epoch"] = epoch
    await ws.send_json(value)


async def send_binary_chunk(ws, kind_code: int, request_id: str, epoch: int, seq: int, data: bytes):
    await ws.send_bytes(pack_binary_chunk(kind_code, request_id, epoch, seq, data))
