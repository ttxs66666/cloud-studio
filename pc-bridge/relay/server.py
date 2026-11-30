"""Standalone PC relay with v1 compatibility and v2 multi-lane/direct-bulk transport."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import hmac
import json
import logging
import os
from pathlib import Path
import re
import socket
import time
import uuid

from aiohttp import WSMsgType, web

from common import (ALLOWED_PATHS, BIN_REQUEST_CHUNK, BIN_RESPONSE_CHUNK,
                    CHUNK_SIZE, IDLE_TIMEOUT, MAX_CONCURRENT, MAX_FRAME,
                    PROTOCOL, PROTOCOL_V2, STREAM_MAX_BYTES,
                    SUPPORTED_PROTOCOLS, atomic_json, decode, digest, encode,
                    headers, send, send_binary_chunk, token,
                    unpack_binary_chunk)


channel_log = logging.getLogger("cloud_studio.pc_channel")
PING_INTERVAL = 20
HEARTBEAT = 55
RECONNECT_GRACE = 55
SESSION_RESUME_GRACE = 65
DRAIN_TIMEOUT = 35
DIRECT_LANE_OPEN_TIMEOUT = 12
DIRECT_LANE_IDLE_TIMEOUT = 60

_HEX32 = re.compile(r"[0-9a-f]{32}")


class DeviceRegistryUnavailable(Exception):
    pass


def failure(status, reason, *, unknown=False):
    return web.json_response({"error": reason, "unknown": unknown}, status=status)


def _tune_socket(request):
    transport = getattr(request, "transport", None)
    if transport is None:
        return
    sock = transport.get_extra_info("socket")
    if sock is None:
        return
    for opt_level, opt_name, val in (
        (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
        (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
    ):
        try:
            sock.setsockopt(opt_level, opt_name, val)
        except OSError:
            pass


class Store:
    """Single daemon writer for private device state."""
    def __init__(self, directory, *, first_port=47800, max_devices=64, clock=time.time):
        if not 0 <= first_port <= 65535 - 64 or not 1 <= max_devices <= 64:
            raise ValueError("Invalid device allocation")
        self.root = Path(directory)
        self.first_port, self.max_devices, self.clock = first_port, max_devices, clock
        self.root.mkdir(parents=True, exist_ok=True)
        self.tokens = self.root / "cloud-tokens"
        self.codes = self.root / "pair-codes"
        self.tokens.mkdir(exist_ok=True)
        self.codes.mkdir(exist_ok=True)
        if os.name != "nt":
            os.chmod(self.root, 0o750)
            os.chmod(self.tokens, 0o750)
            os.chmod(self.codes, 0o750)
        try:
            value = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            value = {"version": 1, "devices": []}
        if value.get("version") != 1 or not isinstance(value.get("devices"), list) or len(value["devices"]) > max_devices:
            raise ValueError("Invalid private relay state")
        self.devices = value["devices"]
        seen_ids, seen_installations, seen_ports = set(), set(), set()
        for row in self.devices:
            if (not re.fullmatch(r"[0-9a-f]{32}", row.get("device_id", "")) or
                    not re.fullmatch(r"[0-9a-f]{64}", row.get("device_token_hash", "")) or
                    not re.fullmatch(r"[0-9a-f]{64}", row.get("installation_hash", "")) or
                    type(row.get("port")) is not int or not 1 <= row["port"] <= 65535 or
                    type(row.get("epoch")) is not int or row["epoch"] < 0 or
                    not isinstance(row.get("display_name"), str) or
                    row["device_id"] in seen_ids or row["installation_hash"] in seen_installations or row["port"] in seen_ports):
                raise ValueError("Invalid device state")
            seen_ids.add(row["device_id"]); seen_installations.add(row["installation_hash"]); seen_ports.add(row["port"])
            row["token_file"] = str(self.tokens / (row["device_id"] + ".token"))
            if not Path(row["token_file"]).is_file():
                raise ValueError("Cloud proxy credential is unavailable")

    def save(self):
        atomic_json(self.root / "state.json", {"version": 1, "devices": self.devices})

    def issue(self, ttl=600):
        if not 30 <= ttl <= 3600:
            raise ValueError("Pairing code lifetime must be 30..3600 seconds")
        code = token()
        atomic_json(self.codes / (digest(code) + ".json"), {"expires_at": self.clock() + ttl})
        return code

    def redeem(self, code, installation_id, display_name):
        if not isinstance(code, str) or not 32 <= len(code) <= 256:
            raise ValueError("Pairing code unavailable")
        installation_hash = digest(str(uuid.UUID(installation_id)))
        if (not isinstance(display_name, str) or not 1 <= len(display_name.strip()) <= 80 or
                any(ord(c) < 32 or ord(c) == 127 for c in display_name)):
            raise ValueError("Invalid device name")
        existing = next((d for d in self.devices if d["installation_hash"] == installation_hash), None)
        if existing is None and len(self.devices) >= self.max_devices:
            raise OverflowError("Device limit reached")
        source = self.codes / (digest(code) + ".json")
        try:
            data = json.loads(source.read_text(encoding="utf-8"))
            if data["expires_at"] <= self.clock():
                raise ValueError("Pairing code unavailable")
            used = source.with_suffix(".used")
            os.replace(source, used)
            used.unlink(missing_ok=True)
        except (OSError, KeyError, TypeError, json.JSONDecodeError):
            raise ValueError("Pairing code unavailable") from None
        device_token = token()
        if existing is None:
            device_id = uuid.uuid4().hex
            cloud_token = token()
            token_file = self.tokens / (device_id + ".token")
            fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(cloud_token + "\n"); stream.flush(); os.fsync(stream.fileno())
            existing = {"device_id": device_id, "installation_hash": installation_hash,
                        "port": self.first_port + len(self.devices) if self.first_port else 0,
                        "token_file": str(token_file), "epoch": 0}
            self.devices.append(existing)
        existing.update(display_name=display_name.strip(), device_token_hash=digest(device_token))
        self.save()
        return existing, device_token

    def register(self, installation_id, display_name, device_token):
        installation_hash = digest(str(uuid.UUID(installation_id)))
        if (not isinstance(display_name, str) or not 1 <= len(display_name.strip()) <= 80 or
                any(ord(c) < 32 or ord(c) == 127 for c in display_name) or
                not isinstance(device_token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{32,256}', device_token)):
            raise ValueError('Invalid registration')
        existing = next((d for d in self.devices if d['installation_hash'] == installation_hash), None)
        if existing is not None:
            if existing.get('disabled', False) or not hmac.compare_digest(existing['device_token_hash'], digest(device_token)):
                raise ValueError('Existing device proof required')
            return existing
        if len(self.devices) >= self.max_devices:
            raise OverflowError('Device limit reached')
        device_id = uuid.uuid4().hex
        token_file = self.tokens / (device_id + '.token')
        fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
        with os.fdopen(fd, 'w', encoding='ascii') as stream:
            stream.write(token() + '\n'); stream.flush(); os.fsync(stream.fileno())
        row = {'device_id': device_id, 'installation_hash': installation_hash,
               'display_name': display_name.strip(), 'device_token_hash': digest(device_token),
               'port': self.first_port + len(self.devices) if self.first_port else 0,
               'token_file': str(token_file), 'epoch': 0}
        self.devices.append(row)
        try:
            self.save()
        except OSError:
            self.devices.pop()
            token_file.unlink(missing_ok=True)
            raise
        return row


@dataclass
class Pending:
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=16))
    ack: asyncio.Future | None = None
    ack_seq: int = -1
    expected_seq: int = 0


@dataclass
class Connection:
    ws: web.WebSocketResponse
    epoch: int
    protocol: int = PROTOCOL
    lane: str = "control"
    route: str = "direct"
    session_id: str | None = None
    pending: dict[str, Pending] = field(default_factory=dict)
    closed: bool = False
    draining: bool = False
    last_activity: float = field(default_factory=time.monotonic)

    def touch(self):
        self.last_activity = time.monotonic()

    def fail_pending(self):
        self.closed = True
        for pending in self.pending.values():
            if pending.ack and not pending.ack.done():
                pending.ack.set_result(False)
            while not pending.queue.empty():
                pending.queue.get_nowait()
            pending.queue.put_nowait({"type": "error", "error": "Device disconnected; request outcome unknown"})


class Relay:
    def __init__(self, store: Store, channel_id='orca'):
        if channel_id not in ('orca', 't3'):
            raise ValueError('Invalid channel')
        self.channel_id = channel_id
        self.store = store
        self.connections: dict[str, Connection] = {}
        self.data_lanes: dict[str, Connection] = {}
        self.direct_lanes: dict[str, Connection] = {}
        self.draining: dict[str, list[Connection]] = {}
        self.sessions: dict[str, tuple[str, int, float]] = {}
        self.direct_waiters: dict[tuple[str, str], asyncio.Future] = {}
        self.runners: dict[str, web.AppRunner] = {}
        self.cloud_tokens = {}
        self.lock = asyncio.Lock()
        self.reconnect_until = {}
        self.pair_attempts = {}
        self.code_issues = {}

    def publish(self):
        rows = []
        for row in self.store.devices:
            conn = self.connections.get(row["device_id"])
            entry = {key: row[key] for key in ("device_id", "display_name", "port", "token_file", "epoch")}
            entry["online"] = conn is not None and not conn.closed
            rows.append(entry)
        atomic_json(self.store.root / "registry.json", {"version": 1, "devices": rows}, 0o640)

    async def start(self):
        for row in self.store.devices:
            await self.listener(row)
        self.store.save()
        self.publish()

    async def pair(self, request):
        now = time.monotonic()
        for key in list(self.pair_attempts):
            if self.pair_attempts[key][0] + 60 < now:
                self.pair_attempts.pop(key)
        key = request.remote or "unknown"
        if len(self.pair_attempts) >= 4096 and key not in self.pair_attempts:
            return failure(429, "Pairing rate limit")
        stamp, count = self.pair_attempts.get(key, (now, 0))
        self.pair_attempts[key] = (stamp, count + 1)
        if count >= 30:
            return failure(429, "Pairing rate limit")
        try:
            if request.content_length is None or request.content_length > 8192:
                return failure(413, "Invalid pairing request size")
            data = await request.json()
            if set(data) != {"code", "installationId", "displayName"}:
                raise ValueError()
            async with self.lock:
                row, device_token = self.store.redeem(data["code"], data["installationId"], data["displayName"])
                await self.listener(row)
                old = self.connections.pop(row["device_id"], None)
                if old:
                    old.fail_pending(); await old.ws.close(code=4001)
                self.store.save(); self.publish()
            return web.json_response({"deviceId": row["device_id"], "deviceToken": device_token, "protocol": PROTOCOL_V2}, headers={"Cache-Control": "no-store"})
        except OverflowError:
            return failure(409, "Device limit reached")
        except (ValueError, TypeError, KeyError, AttributeError):
            return failure(403, "Pairing code or device details unavailable")

    async def register(self, request):
        auth = request.headers.getall("Authorization", [])
        try:
            expected = (self.store.root / "registration-key.sha256").read_text(encoding="ascii").strip()
        except OSError:
            return failure(403, "Registration unavailable")
        if (len(auth) != 1 or not auth[0].startswith("Bearer ") or len(auth[0]) > 300 or
                not re.fullmatch(r"[0-9a-f]{64}", expected) or
                not hmac.compare_digest(expected, digest(auth[0][7:]))):
            return failure(403, "Registration authorization rejected")
        now = time.monotonic()
        stamp, count = self.pair_attempts.get("__registration__", (now, 0))
        if now - stamp > 60:
            stamp, count = now, 0
        self.pair_attempts["__registration__"] = (stamp, count + 1)
        if count >= 30:
            return failure(429, "Registration rate limit")
        try:
            if request.content_length is None or request.content_length > 8192:
                return failure(413, "Invalid registration request size")
            data = await request.json()
            if not isinstance(data, dict) or set(data) != {"installationId", "displayName", "deviceToken"}:
                raise ValueError()
            async with self.lock:
                row = self.store.register(data["installationId"], data["displayName"], data["deviceToken"])
                await self.listener(row); self.store.save(); self.publish()
            return web.json_response({"deviceId": row["device_id"], "protocol": PROTOCOL_V2}, headers={"Cache-Control": "no-store"})
        except OverflowError:
            return failure(409, "Device limit reached")
        except (ValueError, TypeError, KeyError, AttributeError):
            return failure(403, "Device details or existing device proof rejected")

    async def issue_code(self, request):
        row = self.authenticated_device(request)
        if row is None:
            return failure(403, "Device authorization rejected")
        if request.content_length not in (None, 0) or request.headers.get("Transfer-Encoding"):
            return failure(400, "Pair-code request must have an empty body")
        async with self.lock:
            if self.authenticated_device(request) is not row:
                return failure(403, "Device authorization rejected")
            now = time.monotonic()
            previous = self.code_issues.get(row["device_id"])
            if previous is not None and now - previous < 60:
                return failure(429, "Pair-code rate limit; retry in one minute")
            self.code_issues[row["device_id"]] = now
            code = self.store.issue(3600)
            expires_at = int(self.store.clock()) + 3600
        return web.json_response({"code": code, "expiresAt": expires_at, "expiresIn": 3600},
                                 headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    async def listener(self, row):
        device_id = row["device_id"]
        if device_id in self.runners:
            return
        self.cloud_tokens[device_id] = Path(row["token_file"]).read_text(encoding="ascii").strip()
        app = web.Application(client_max_size=0)
        async def proxy(request):
            return await self.proxy(device_id, request)
        app.router.add_route("*", "/{tail:.*}", proxy)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
        await runner.setup()
        try:
            site = web.TCPSite(runner, "127.0.0.1", row["port"])
            await site.start()
            row["port"] = site._server.sockets[0].getsockname()[1]
        except BaseException:
            await runner.cleanup()
            raise
        self.runners[device_id] = runner

    async def evict_device(self, device_id: str, close_code: int = 4003):
        """Force-close all control, data, direct-data and draining sockets for one device."""
        targets = []
        async with self.lock:
            self.reconnect_until.pop(device_id, None)
            self.sessions.pop(device_id, None)
            for mapping in (self.connections, self.data_lanes, self.direct_lanes):
                conn = mapping.pop(device_id, None)
                if conn is not None:
                    conn.fail_pending()
                    targets.append(conn)
            for conn in self.draining.pop(device_id, []):
                conn.fail_pending()
                targets.append(conn)
            for key in [k for k in self.direct_waiters if k[0] == device_id]:
                fut = self.direct_waiters.pop(key, None)
                if fut and not fut.done():
                    fut.set_result(None)
            self.publish()
        await asyncio.gather(*(c.ws.close(code=close_code) for c in targets), return_exceptions=True)

    async def close(self):
        targets = []
        for mapping in (self.connections, self.data_lanes, self.direct_lanes):
            for conn in tuple(mapping.values()):
                conn.fail_pending()
                targets.append(conn)
            mapping.clear()
        for group in tuple(self.draining.values()):
            for conn in group:
                conn.fail_pending()
                targets.append(conn)
        self.draining.clear()
        self.sessions.clear()
        for fut in self.direct_waiters.values():
            if not fut.done():
                fut.set_result(None)
        self.direct_waiters.clear()
        self.publish()
        await asyncio.gather(*(c.ws.close() for c in targets), return_exceptions=True)
        for runner in self.runners.values():
            await runner.cleanup()
        self.runners.clear()

    def authenticated_device(self, request):
        auth = request.headers.getall("Authorization", [])
        if len(auth) != 1 or not auth[0].startswith("Bearer ") or len(auth[0]) > 300:
            return None
        device_hash = digest(auth[0][7:])
        return next((d for d in self.store.devices if not d.get("disabled", False) and
                     hmac.compare_digest(device_hash, d["device_token_hash"])), None)

    def _detect_route(self, request) -> str:
        via = request.headers.get("X-Orca-Via-Relay", "").strip().lower()
        if via in ("relay", "1", "true"):
            return "relay"
        declared = request.headers.get("X-Orca-Route", "").strip().lower()
        return "relay" if declared == "relay" else "direct"

    def _active_lane(self, mapping: dict[str, Connection], device_id: str, control: Connection) -> Connection | None:
        lane = mapping.get(device_id)
        if (lane is None or lane.closed or lane.draining or lane.ws.closed
                or lane.epoch != control.epoch
                or (control.session_id and lane.session_id != control.session_id)):
            return None
        return lane

    async def _drain_connection(self, device_id: str, conn: Connection):
        try:
            try:
                await send(conn.ws, "drain", epoch=conn.epoch, protocol=conn.protocol)
            except (ConnectionError, OSError, RuntimeError):
                pass
            deadline = time.monotonic() + DRAIN_TIMEOUT
            while not conn.closed and conn.pending and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            if not conn.ws.closed:
                await conn.ws.close(code=1000)
        finally:
            async with self.lock:
                group = self.draining.get(device_id)
                if group and conn in group:
                    group.remove(conn)
                    if not group:
                        self.draining.pop(device_id, None)

    async def connect(self, request):
        try:
            row = self.authenticated_device(request)
        except DeviceRegistryUnavailable:
            return failure(503, "Device registry temporarily unavailable")
        if row is None:
            return failure(403, "Device authorization rejected")

        raw_proto = request.headers.get("X-Orca-Protocol", "1").strip()
        protocol = PROTOCOL_V2 if raw_proto == "2" else PROTOCOL
        lane = request.headers.get("X-Orca-Lane", "control").strip().lower()
        if lane not in ("control", "data", "direct-data"):
            return failure(400, "Invalid channel lane")
        if lane != "control" and protocol < PROTOCOL_V2:
            return failure(400, "Data lanes require protocol v2")
        session_id = request.headers.get("X-Orca-Session", "").strip().lower() or None
        if session_id is not None and _HEX32.fullmatch(session_id) is None:
            return failure(400, "Invalid session identifier")
        lane_id = request.headers.get("X-Orca-Lane-Id", "").strip().lower() or None
        if lane_id is not None and _HEX32.fullmatch(lane_id) is None:
            return failure(400, "Invalid lane identifier")
        handoff = request.headers.get("X-Orca-Handoff", "").strip() == "1"
        route = self._detect_route(request)
        if lane == "direct-data" and route != "direct":
            return failure(403, "Direct transfer lane must bypass relay")

        device_hash = digest(request.headers["Authorization"][7:])
        _tune_socket(request)
        ws = web.WebSocketResponse(heartbeat=HEARTBEAT, max_msg_size=MAX_FRAME, compress=False)
        await ws.prepare(request)
        device_id = row["device_id"]
        slot = self.store.devices.index(row) + 1

        if lane in ("data", "direct-data"):
            return await self._serve_data_lane(request, ws, row, device_hash, slot, protocol, lane, route, session_id, lane_id)

        old_to_close = None
        old_to_drain = None
        data_to_drain = None
        resumed = False
        async with self.lock:
            try:
                eligible = self.authenticated_device(request) is row
            except DeviceRegistryUnavailable:
                await ws.close(code=1013); return ws
            if not eligible or not hmac.compare_digest(device_hash, row["device_token_hash"]):
                await ws.close(code=4003); return ws

            old = self.connections.get(device_id)
            now = time.time()
            if (handoff and old is not None and not old.closed and session_id
                    and old.session_id == session_id):
                # Make-Before-Break: keep epoch, drain old socket gracefully.
                epoch = old.epoch
                old.draining = True
                self.draining.setdefault(device_id, []).append(old)
                old_to_drain = old
                resumed = True
                old_data = self.data_lanes.get(device_id)
                if old_data is not None and old_data.route != route:
                    self.data_lanes.pop(device_id, None)
                    old_data.draining = True
                    self.draining.setdefault(device_id, []).append(old_data)
                    data_to_drain = old_data
            else:
                if old is not None:
                    old.fail_pending()
                    old_to_close = old
                prev = self.sessions.get(device_id)
                if (old is None and session_id and prev is not None
                        and prev[0] == session_id and prev[2] >= now):
                    epoch = prev[1]
                    resumed = True
                else:
                    row["epoch"] += 1
                    epoch = row["epoch"]
                    self.store.save()
                    # New epoch invalidates any stale data/direct lanes.
                    for mapping in (self.data_lanes, self.direct_lanes):
                        stale = mapping.pop(device_id, None)
                        if stale is not None:
                            stale.fail_pending()
                            asyncio.create_task(stale.ws.close(code=4001))

            conn = Connection(ws=ws, epoch=epoch, protocol=protocol, lane="control",
                              route=route, session_id=session_id)
            try:
                await send(ws, "hello", epoch=conn.epoch, protocol=protocol,
                           deviceId=device_id, channelId=self.channel_id,
                           lane="control", route=route, resumed=resumed)
            except (ConnectionError, OSError, RuntimeError):
                await ws.close()
                return ws
            self.connections[device_id] = conn
            if session_id:
                self.sessions[device_id] = (session_id, epoch, now + SESSION_RESUME_GRACE)
            self.reconnect_until.pop(device_id, None)
            self.publish()

        if old_to_close is not None:
            asyncio.create_task(old_to_close.ws.close(code=4001))
        if old_to_drain is not None:
            asyncio.create_task(self._drain_connection(device_id, old_to_drain))
        if data_to_drain is not None:
            asyncio.create_task(self._drain_connection(device_id, data_to_drain))

        await self._pump_ws(ws, conn, device_id, slot)
        return ws

    async def _serve_data_lane(self, request, ws, row, device_hash, slot, protocol, lane, route, session_id, lane_id):
        device_id = row["device_id"]
        mapping = self.direct_lanes if lane == "direct-data" else self.data_lanes
        old_to_drain = None
        async with self.lock:
            try:
                eligible = self.authenticated_device(request) is row
            except DeviceRegistryUnavailable:
                await ws.close(code=1013); return ws
            control = self.connections.get(device_id)
            if (not eligible or not hmac.compare_digest(device_hash, row["device_token_hash"])
                    or control is None or control.closed
                    or not session_id or control.session_id != session_id):
                await ws.close(code=4003); return ws
            old_lane = mapping.get(device_id)
            if old_lane is not None and not old_lane.closed:
                old_lane.draining = True
                self.draining.setdefault(device_id, []).append(old_lane)
                old_to_drain = old_lane
            conn = Connection(ws=ws, epoch=control.epoch, protocol=protocol, lane=lane,
                              route=route, session_id=session_id)
            try:
                await send(ws, "hello", epoch=conn.epoch, protocol=protocol,
                           deviceId=device_id, channelId=self.channel_id,
                           lane=lane, route=route, laneId=lane_id or "")
            except (ConnectionError, OSError, RuntimeError):
                await ws.close()
                return ws
            mapping[device_id] = conn
            if lane == "direct-data":
                for key in list(self.direct_waiters):
                    if key[0] == device_id and (lane_id is None or key[1] == lane_id):
                        fut = self.direct_waiters.pop(key, None)
                        if fut and not fut.done():
                            fut.set_result(conn)

        if old_to_drain is not None:
            asyncio.create_task(self._drain_connection(device_id, old_to_drain))

        await self._pump_ws(ws, conn, device_id, slot, idle_close=(DIRECT_LANE_IDLE_TIMEOUT if lane == "direct-data" else None))
        return ws

    async def _pump_ws(self, ws, conn: Connection, device_id: str, slot: int, *, idle_close: int | None = None):
        async def keepalive():
            while not ws.closed:
                await asyncio.sleep(PING_INTERVAL)
                if idle_close is not None and not conn.pending and (time.monotonic() - conn.last_activity) >= idle_close:
                    await ws.close(code=1000)
                    return
                await ws.ping()

        pinger = asyncio.create_task(keepalive())
        started = time.monotonic()
        channel_log.info("pc_channel connected slot=%d epoch=%d proto=%d lane=%s route=%s",
                         slot, conn.epoch, conn.protocol, conn.lane, conn.route)
        reason = "transport"
        try:
            while True:
                msg = await ws.receive()
                conn.touch()
                if msg.type == WSMsgType.BINARY:
                    if conn.protocol < PROTOCOL_V2:
                        reason = "invalid-frame"
                        await ws.close(code=4002); break
                    kind_code, req_id, frame_epoch, seq, payload = unpack_binary_chunk(msg.data)
                    if frame_epoch != conn.epoch or kind_code != BIN_RESPONSE_CHUNK:
                        continue
                    pending = conn.pending.get(req_id)
                    if pending is None:
                        continue
                    pending.queue.put_nowait({"type": "response_chunk_bin", "seq": seq, "bytes": payload})
                    continue
                if msg.type != WSMsgType.TEXT:
                    if msg.type == WSMsgType.CLOSE:
                        if msg.data not in (1012, 1013):
                            reason = "peer-close"
                        break
                    if msg.type in (WSMsgType.ERROR, WSMsgType.CLOSED, WSMsgType.CLOSING):
                        break
                    reason = "invalid-frame"
                    await ws.close(code=4002); break
                data = json.loads(msg.data)
                if not isinstance(data, dict) or data.get("v") not in SUPPORTED_PROTOCOLS:
                    raise ValueError("Invalid channel frame")
                if data.get("epoch") != conn.epoch:
                    continue
                kind = data.get("type")
                if kind == "ping_app":
                    await send(ws, "pong_app", epoch=conn.epoch, protocol=conn.protocol, ts=data.get("ts"))
                    continue
                if kind == "pong_app":
                    continue
                pending = conn.pending.get(data.get("id"))
                if pending is None:
                    continue
                if kind == "request_ack":
                    if pending.ack and not pending.ack.done() and data.get("seq") == pending.ack_seq:
                        pending.ack.set_result(True)
                elif kind in ("response_start", "response_chunk", "response_end", "error"):
                    pending.queue.put_nowait(data)
                else:
                    raise ValueError("Invalid channel frame type")
        except (ValueError, asyncio.QueueFull, TypeError):
            reason = "invalid-frame"
            await ws.close(code=4002)
        finally:
            if conn.draining:
                reason = "handoff-drain"
            elif conn.closed:
                reason = "server-close"
            pending_count = len(conn.pending)
            conn.fail_pending()
            if conn.lane == "control":
                if self.connections.get(device_id) is conn:
                    self.connections.pop(device_id, None)
                    if reason == "transport":
                        self.reconnect_until[device_id] = int(time.time()) + RECONNECT_GRACE
                        if conn.session_id:
                            self.sessions[device_id] = (conn.session_id, conn.epoch, time.time() + SESSION_RESUME_GRACE)
                    elif reason == "peer-close":
                        self.sessions.pop(device_id, None)
                    self.publish()
            elif conn.lane == "data":
                if self.data_lanes.get(device_id) is conn:
                    self.data_lanes.pop(device_id, None)
            elif conn.lane == "direct-data":
                if self.direct_lanes.get(device_id) is conn:
                    self.direct_lanes.pop(device_id, None)
            pinger.cancel()
            await asyncio.gather(pinger, return_exceptions=True)
            channel_log.info("pc_channel closed slot=%d epoch=%d proto=%d lane=%s route=%s reason=%s code=%s duration_s=%d pending=%d",
                             slot, conn.epoch, conn.protocol, conn.lane, conn.route, reason, ws.close_code,
                             time.monotonic() - started, pending_count)

    async def _acquire_direct_lane(self, device_id: str, control: Connection) -> Connection | None:
        existing = self._active_lane(self.direct_lanes, device_id, control)
        if existing is not None:
            return existing
        if control.protocol < PROTOCOL_V2:
            return None
        lane_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        key = (device_id, lane_id)
        self.direct_waiters[key] = fut
        try:
            await send(control.ws, "open_direct_lane", epoch=control.epoch,
                       protocol=control.protocol, laneId=lane_id)
            lane = await asyncio.wait_for(fut, DIRECT_LANE_OPEN_TIMEOUT)
            if lane is not None and not lane.closed and not lane.ws.closed:
                return lane
            return self._active_lane(self.direct_lanes, device_id, control)
        except (asyncio.TimeoutError, ConnectionError, OSError, RuntimeError):
            return None
        finally:
            self.direct_waiters.pop(key, None)

    async def proxy(self, device_id, request):
        if ALLOWED_PATHS.get(request.path) != request.method or request.query_string:
            return failure(404, "Unknown worker endpoint")
        auth = request.headers.getall("Authorization", [])
        if len(auth) != 1 or not hmac.compare_digest(auth[0], "Bearer " + self.cloud_tokens[device_id]):
            return failure(403, "Cloud proxy authorization rejected")
        control = self.connections.get(device_id)
        if control is None or control.closed:
            return failure(503, "Selected device is offline", unknown=True)
        if request.headers.getall("X-Orca-PC-Epoch", []) != [str(control.epoch)]:
            return failure(409, "Device selection expired; select this device again", unknown=True)
        if request.content_length is None and request.method != "GET":
            return failure(411, "Content-Length is required")
        if (request.content_length or 0) > STREAM_MAX_BYTES:
            return failure(413, "Request exceeds transfer limit")

        is_stream = request.path in ("/stream/read", "/stream/write")
        prefer_route = request.headers.get("X-Orca-Route-Prefer", "").strip().lower()
        target = control
        if is_stream and prefer_route == "direct":
            if control.route == "direct":
                target = self._active_lane(self.data_lanes, device_id, control) or control
            else:
                direct = await self._acquire_direct_lane(device_id, control)
                if direct is None:
                    return failure(503, "大文件(>10MB)需要直连通道，当前未能建立直连，请检查本机到云端主节点的直连网络后重试。", unknown=False)
                target = direct
        elif is_stream:
            target = self._active_lane(self.data_lanes, device_id, control) or control

        if len(target.pending) >= MAX_CONCURRENT:
            return failure(429, "Device concurrency limit reached")
        request_id, pending = uuid.uuid4().hex, Pending()
        target.pending[request_id] = pending
        target.touch()
        use_binary = target.protocol >= PROTOCOL_V2
        response, upload = None, None
        try:
            await send(target.ws, "request_start", request_id, target.epoch, protocol=target.protocol,
                       method=request.method, path=request.path, headers=headers(request.headers),
                       length=request.content_length or 0)

            async def transmit():
                try:
                    total, seq = 0, 0
                    async for chunk in request.content.iter_chunked(CHUNK_SIZE):
                        total += len(chunk)
                        target.touch()
                        pending.ack_seq = seq
                        pending.ack = asyncio.get_running_loop().create_future()
                        if use_binary:
                            await send_binary_chunk(target.ws, BIN_REQUEST_CHUNK, request_id, target.epoch, seq, chunk)
                        else:
                            await send(target.ws, "request_chunk", request_id, target.epoch,
                                       protocol=target.protocol, seq=seq, data=encode(chunk))
                        accepted = await asyncio.wait_for(pending.ack, IDLE_TIMEOUT)
                        if not accepted:
                            raise ConnectionError()
                        seq += 1
                    if total != (request.content_length or 0):
                        raise ValueError("Incomplete request")
                    await send(target.ws, "request_end", request_id, target.epoch, protocol=target.protocol)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    try:
                        pending.queue.put_nowait({"type": "error", "error": "Request upload failed; outcome unknown"})
                    except asyncio.QueueFull:
                        pass

            upload = asyncio.create_task(transmit())
            first = await asyncio.wait_for(pending.queue.get(), IDLE_TIMEOUT)
            if first.get("type") != "response_start" or type(first.get("status")) is not int or not 100 <= first["status"] <= 599:
                raise ConnectionError()
            response_headers = headers(first.get("headers", {}))
            response_headers["X-Orca-Route-Used"] = target.route
            response = web.StreamResponse(status=first["status"], headers=response_headers)
            await response.prepare(request)
            received = 0
            while True:
                frame = await asyncio.wait_for(pending.queue.get(), IDLE_TIMEOUT)
                target.touch()
                if frame["type"] == "response_end":
                    if "content-length" in response_headers and received != int(response_headers["content-length"]):
                        raise ValueError("Incomplete response")
                    await response.write_eof()
                    return response
                if frame["type"] == "response_chunk_bin":
                    if frame.get("seq") != pending.expected_seq:
                        raise ConnectionError()
                    chunk = frame["bytes"]
                elif frame["type"] == "response_chunk":
                    if frame.get("seq") != pending.expected_seq:
                        raise ConnectionError()
                    chunk = decode(frame.get("data"))
                else:
                    raise ConnectionError()
                received += len(chunk)
                await response.write(chunk)
                await send(target.ws, "response_ack", request_id, target.epoch,
                           protocol=target.protocol, seq=pending.expected_seq)
                pending.expected_seq += 1
        except (asyncio.TimeoutError, ConnectionError, OSError, ValueError, TypeError, KeyError, RuntimeError):
            if response is not None and response.prepared:
                if request.transport:
                    request.transport.close()
                return response
            return failure(502, "PC channel failed or timed out; request outcome unknown", unknown=True)
        finally:
            target.pending.pop(request_id, None)
            if upload:
                upload.cancel()
                await asyncio.gather(upload, return_exceptions=True)
            if not target.closed:
                try:
                    await send(target.ws, "cancel", request_id, target.epoch, protocol=target.protocol)
                except (ConnectionError, RuntimeError, OSError):
                    pass


RELAY_KEY = web.AppKey("relay", Relay)


def create_app(store: Store, *, channel_id: str = "orca") -> web.Application:
    relay = Relay(store, channel_id=channel_id)
    app = web.Application(client_max_size=8192)
    app[RELAY_KEY] = relay
    app.router.add_post("/_pc/pair", relay.pair)
    app.router.add_post("/_pc/register", relay.register)
    app.router.add_post("/_pc/pair-code", relay.issue_code)
    app.router.add_get("/_pc/connect", relay.connect)

    async def health(_request):
        return web.json_response({"ok": True, "protocol": PROTOCOL_V2, "supportedProtocols": list(SUPPORTED_PROTOCOLS)})

    app.router.add_get("/_pc/health", health)

    async def _start(_app):
        await relay.start()

    async def _stop(_app):
        await relay.close()

    app.on_startup.append(_start)
    app.on_shutdown.append(_stop)
    return app


def main():
    parser = argparse.ArgumentParser(description="Cloud Studio Protocol v2 outbound PC relay")
    parser.add_argument("--state-dir", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    issue = commands.add_parser("issue-code")
    issue.add_argument("--ttl", type=int, default=600)
    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=18348)
    serve.add_argument("--first-proxy-port", type=int, default=47800)
    serve.add_argument("--channel-id", default="orca", choices=("orca", "t3"))
    args = parser.parse_args()
    for name in ("aiohttp.access", "aiohttp.server", "aiohttp.client", "asyncio"):
        logging.getLogger(name).disabled = True
    store = Store(args.state_dir, first_port=getattr(args, "first_proxy_port", 47800))
    if args.command == "issue-code":
        print(store.issue(args.ttl))
        return
    lock = open(store.root / "server.lock", "a+")
    if os.name == "nt":
        import msvcrt
        lock.write("0"); lock.flush(); lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    web.run_app(create_app(store, channel_id=args.channel_id), host=args.host, port=args.port, access_log=None, print=None)


if __name__ == "__main__":
    main()
