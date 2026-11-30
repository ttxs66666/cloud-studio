"""Protocol v2 multi-lane TLS transport for Cloud Studio PC Bridge.

Supports:
- Direct HTTPS origin by default, with optional reverse-proxy relay support
- Logical origin preservation (pairing stays tied to the primary studio origin)
- Separate control lane + data lane with binary chunk frames (eliminates head-of-line blocking & base64 overhead)
- On-demand direct-data lane for large (>10 MB) upload/download transfers when running over a relay
- Proactive Make-Before-Break socket refresh & live route handoff without bumping epoch
- Tolerant heartbeat + fast jittered reconnect
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import random
import re
import socket
import threading
import time
import urllib.parse
import uuid

import aiohttp

from common import (ALLOWED_PATHS, BIN_REQUEST_CHUNK, BIN_RESPONSE_CHUNK,
                    CHUNK_SIZE, IDLE_TIMEOUT, MAX_CONCURRENT, MAX_FRAME,
                    PROTOCOL, PROTOCOL_V2, SUPPORTED_PROTOCOLS, decode, encode,
                    headers, send, send_binary_chunk, unpack_binary_chunk)


ROUTE_MODES = ("direct", "relay")
APP_PING_INTERVAL = 20
APP_PING_TIMEOUT = 35
PROACTIVE_HANDOFF_SECONDS = 720  # 12 minutes Make-Before-Break refresh
RECONNECT_BACKOFF = (0.5, 1.0, 2.0, 3.0, 5.0)


class PairingError(Exception):
    pass


def _prefix(value):
    if not isinstance(value, str) or value not in ("/_pc", "/_pc_t3"):
        raise ValueError("Invalid trusted relay prefix")
    return value


def _origin(base_url, *, allow_insecure=False):
    value = urllib.parse.urlsplit(base_url)
    if (value.scheme not in (("https", "http") if allow_insecure else ("https",)) or
            not value.hostname or value.username or value.password or
            value.path not in ("", "/") or value.query or value.fragment):
        raise ValueError("A trusted HTTPS origin is required")
    return urllib.parse.urlunsplit((value.scheme, value.netloc, "", "", ""))


def _endpoint(url, *, allow_insecure=False):
    """Validate a transport endpoint URL (allows an optional safe path prefix like /_relay)."""
    value = urllib.parse.urlsplit(url)
    if (value.scheme not in (("https", "http") if allow_insecure else ("https",)) or
            not value.hostname or value.username or value.password or
            value.query or value.fragment):
        raise ValueError("A trusted HTTPS transport endpoint is required")
    path = value.path.rstrip("/")
    if path and not re.fullmatch(r"(?:/[A-Za-z0-9._-]+){1,4}", path):
        raise ValueError("Invalid transport endpoint path")
    return urllib.parse.urlunsplit((value.scheme, value.netloc, path, "", ""))


def _ws_endpoint(http_endpoint: str) -> str:
    return http_endpoint.replace("https://", "wss://", 1).replace("http://", "ws://", 1)


def _tune_ws_socket(ws):
    try:
        writer = getattr(ws, "_writer", None)
        transport = getattr(writer, "transport", None)
        sock = transport.get_extra_info("socket") if transport else None
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        pass


async def _pair(base_url, code, installation_id, display_name, *, allow_insecure=False, relay_prefix="/_pc", endpoint_url=None):
    target = _endpoint(endpoint_url or base_url, allow_insecure=allow_insecure)
    prefix = _prefix(relay_prefix)
    try:
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.post(target + prefix + "/pair", json={"code": code,
                                    "installationId": installation_id, "displayName": display_name},
                                    allow_redirects=False, proxy=None) as response:
                raw = await response.content.read(8193)
                if response.status != 200:
                    raise PairingError("Pairing was rejected or unavailable; check the one-use code")
                if len(raw) > 8192:
                    raise ValueError()
                result = json.loads(raw)
                if (not isinstance(result, dict) or result.get("protocol") not in SUPPORTED_PROTOCOLS or
                        not re.fullmatch(r"[0-9a-f]{32}", result.get("deviceId", "")) or
                        not isinstance(result.get("deviceToken"), str) or not 32 <= len(result["deviceToken"]) <= 256):
                    raise ValueError()
                return result
    except PairingError:
        raise
    except Exception:
        raise PairingError("Pairing failed or timed out; code may have been consumed. Request a new code before pairing again") from None


def pair(base_url: str, code: str, installation_id: str, display_name: str, *, relay_prefix="/_pc", endpoint_url=None) -> dict:
    return asyncio.run(_pair(base_url, code, installation_id, display_name, relay_prefix=relay_prefix, endpoint_url=endpoint_url))


async def _register_device(base_url, registration_key, installation_id, display_name, device_token, *, allow_insecure=False, relay_prefix="/_pc", endpoint_url=None):
    target = _endpoint(endpoint_url or base_url, allow_insecure=allow_insecure)
    prefix = _prefix(relay_prefix)
    try:
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.post(target + prefix + "/register", json={
                "installationId": installation_id, "displayName": display_name, "deviceToken": device_token},
                headers={"Authorization": "Bearer " + registration_key}, allow_redirects=False, proxy=None) as response:
                raw = await response.content.read(8193)
                if response.status != 200 or len(raw) > 8192:
                    raise PairingError("Device registration was rejected or unavailable")
                result = json.loads(raw)
                if (not isinstance(result, dict) or result.get("protocol") not in SUPPORTED_PROTOCOLS or
                        not re.fullmatch(r"[0-9a-f]{32}", result.get("deviceId", ""))):
                    raise ValueError()
                result["deviceToken"] = device_token
                return result
    except PairingError:
        raise
    except Exception:
        raise PairingError("Device registration was not confirmed; retry using this computer's saved registration") from None


def register_device(base_url, registration_key, installation_id, display_name, device_token, *, relay_prefix="/_pc", endpoint_url=None):
    return asyncio.run(_register_device(base_url, registration_key, installation_id, display_name, device_token,
                                        relay_prefix=relay_prefix, endpoint_url=endpoint_url))


async def _issue_code(base_url, device_token, *, allow_insecure=False, relay_prefix="/_pc", endpoint_url=None):
    target = _endpoint(endpoint_url or base_url, allow_insecure=allow_insecure)
    prefix = _prefix(relay_prefix)
    try:
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.post(target + prefix + "/pair-code", data=b"",
                                    headers={"Authorization": "Bearer " + device_token},
                                    allow_redirects=False, proxy=None) as response:
                raw = await response.content.read(8193)
                if response.status == 429:
                    raise PairingError("A pairing code was recently issued; retry in one minute")
                if response.status != 200:
                    raise PairingError("Pairing-code authorization rejected or service unavailable")
                if len(raw) > 8192:
                    raise ValueError()
                result = json.loads(raw)
                if (not isinstance(result, dict) or not isinstance(result.get("code"), str) or
                        not 32 <= len(result["code"]) <= 256 or type(result.get("expiresAt")) is not int or
                        type(result.get("expiresIn")) is not int or not 1 <= result["expiresIn"] <= 3600):
                    raise ValueError()
                return result
    except PairingError:
        raise
    except Exception:
        raise PairingError("Pairing-code request failed or timed out; retry after one minute") from None


def issue_code(base_url: str, device_token: str, *, relay_prefix="/_pc", endpoint_url=None) -> dict:
    return asyncio.run(_issue_code(base_url, device_token, relay_prefix=relay_prefix, endpoint_url=endpoint_url))


async def _probe_one(session, url: str) -> dict:
    started = time.monotonic()
    try:
        async with session.get(url, allow_redirects=False, proxy=None) as resp:
            await resp.content.read(4096)
            rtt_ms = int(round((time.monotonic() - started) * 1000))
            if resp.status == 200:
                return {"ok": True, "rtt_ms": rtt_ms, "status": resp.status, "error": ""}
            return {"ok": False, "rtt_ms": rtt_ms, "status": resp.status, "error": f"HTTP {resp.status}"}
    except asyncio.TimeoutError:
        return {"ok": False, "rtt_ms": None, "status": 0, "error": "连接超时"}
    except Exception:
        return {"ok": False, "rtt_ms": None, "status": 0, "error": "连接失败"}


async def _probe_routes(base_url: str, *, allow_insecure: bool = False) -> dict:
    endpoint = _endpoint(base_url, allow_insecure=allow_insecure)
    timeout = aiohttp.ClientTimeout(total=7, sock_connect=5, sock_read=5)
    async with aiohttp.ClientSession(trust_env=False, timeout=timeout) as session:
        result = await _probe_one(session, endpoint + "/.well-known/t3/environment")
    return {"direct": result, "checked_at": time.time()}


def probe_routes(base_url: str, *, allow_insecure: bool = False) -> dict:
    return asyncio.run(_probe_routes(base_url, allow_insecure=allow_insecure))

@dataclass
class Request:
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=16))
    task: asyncio.Task | None = None
    ack: asyncio.Future | None = None
    ack_seq: int = -1
    expected_seq: int = 0
    ended: bool = False


def _notify(callback, **value):
    if callback:
        callback(value)


class _Supervisor:
    def __init__(self, config, stop_event, on_state, *, allow_insecure=False, route_box=None):
        self.direct_origin = _origin(config["base_url"], allow_insecure=allow_insecure)
        relay_url = config.get("relay_url")
        self.relay_endpoint = _endpoint(relay_url, allow_insecure=allow_insecure) if relay_url else None
        self.prefix = _prefix(config.get("relay_prefix", "/_pc"))
        self.device_id = config["device_id"]
        self.device_token = config["device_token"]
        self.local_port = config["local_port"]
        self.local_token = config["local_token"]
        if (not re.fullmatch(r"[0-9a-f]{32}", self.device_id) or type(self.local_port) is not int or not 1 <= self.local_port <= 65535 or
                not all(isinstance(t, str) and 16 <= len(t) <= 4096 and not any(c.isspace() for c in t)
                        for t in (self.device_token, self.local_token))):
            raise ValueError("Invalid device transport configuration")
        self.local_origin = "http://127.0.0.1:" + str(self.local_port)
        self.stop_event = stop_event
        self.on_state = on_state
        self.route_box = route_box or {"mode": config.get("route_mode", "direct"), "generation": 0}
        self.session_id = uuid.uuid4().hex
        self.connection_id = uuid.uuid4().hex
        self.epoch = None
        self.protocol = PROTOCOL_V2
        self.active_route = self._desired_route()
        self.reconnect_count = 0
        self.last_rtt_ms = None
        self.connected_since = None
        self.direct_lane_count = 0
        self.data_lane_task: asyncio.Task | None = None
        self.data_lane_stop: asyncio.Event | None = None
        self.direct_lane_tasks: set[asyncio.Task] = set()
        self.drain_tasks: set[asyncio.Task] = set()
        self.handoff_event = asyncio.Event()
        self.current_route_gen = self.route_box.get("generation", 0)
        self.auth_rejected = False

    def _desired_route(self) -> str:
        mode = self.route_box.get("mode", "direct")
        return "relay" if mode == "relay" and self.relay_endpoint else "direct"

    def _endpoint_for(self, route: str) -> str:
        return (self.relay_endpoint if route == "relay" else None) or self.direct_origin

    def _emit_connected(self):
        _notify(
            self.on_state,
            state="connected",
            device_id=self.device_id,
            epoch=self.epoch,
            connection_id=self.connection_id,
            active_route=self.active_route,
            transport_protocol=self.protocol,
            reconnect_count=self.reconnect_count,
            last_rtt_ms=self.last_rtt_ms,
            connected_since=self.connected_since,
            direct_lane_active=self.direct_lane_count > 0,
        )

    async def _open_ws(self, session, route: str, lane: str, *, handoff: bool = False, lane_id: str | None = None):
        ws_url = _ws_endpoint(self._endpoint_for(route)) + self.prefix + "/connect"
        req_headers = {
            "Authorization": "Bearer " + self.device_token,
            "X-Orca-Protocol": str(PROTOCOL_V2),
            "X-Orca-Lane": lane,
            "X-Orca-Route": route,
            "X-Orca-Session": self.session_id,
        }
        if handoff:
            req_headers["X-Orca-Handoff"] = "1"
        if lane_id:
            req_headers["X-Orca-Lane-Id"] = lane_id
        ws = await session.ws_connect(
            ws_url,
            headers=req_headers,
            heartbeat=50,
            max_msg_size=MAX_FRAME,
            compress=0,
            proxy=None,
            timeout=aiohttp.ClientWSTimeout(ws_close=3),
        )
        _tune_ws_socket(ws)
        try:
            hello = await asyncio.wait_for(ws.receive_json(), 20)
        except Exception:
            await ws.close()
            raise
        proto = hello.get("v")
        if (proto not in SUPPORTED_PROTOCOLS or hello.get("type") != "hello" or
                hello.get("deviceId") != self.device_id or
                type(hello.get("epoch")) is not int or hello["epoch"] < 1 or
                (self.prefix == "/_pc_t3" and hello.get("channelId") != "t3") or
                (self.prefix == "/_pc" and hello.get("channelId", "orca") != "orca")):
            await ws.close()
            raise ValueError("Device identity mismatch")
        return ws, hello

    async def _run_lane_loop(self, session, ws, epoch: int, protocol: int, lane: str, *,
                             local_stop: asyncio.Event | None = None,
                             on_open_direct=None, on_drain=None, track_rtt: bool = False):
        jobs: dict[str, Request] = {}
        use_binary = protocol >= PROTOCOL_V2
        last_pong = [time.monotonic()]
        ping_sent_at = [0.0]

        async def execute(request_id: str, frame: dict, request: Request):
            try:
                length = frame["length"]
                outgoing = headers(frame.get("headers", {}))
                outgoing["Authorization"] = "Bearer " + self.local_token
                outgoing["X-Orca-Connection"] = self.connection_id
                outgoing["Content-Length"] = str(length)
                outgoing.pop("content-length", None)
                outgoing["Accept-Encoding"] = "identity"

                async def body():
                    total = 0
                    while True:
                        chunk_frame = await asyncio.wait_for(request.queue.get(), IDLE_TIMEOUT)
                        if chunk_frame is None:
                            if total != length:
                                raise ValueError("Incomplete channel request")
                            return
                        chunk = chunk_frame["bytes"] if "bytes" in chunk_frame else decode(chunk_frame["data"])
                        total += len(chunk)
                        if total > length:
                            raise ValueError("Invalid channel request length")
                        await send(ws, "request_ack", request_id, epoch, protocol=protocol, seq=chunk_frame["seq"])
                        yield chunk

                async with session.request(frame["method"], self.local_origin + frame["path"],
                                           headers=outgoing, data=body(), allow_redirects=False, proxy=None) as response:
                    await send(ws, "response_start", request_id, epoch, protocol=protocol,
                               status=response.status, headers=headers(response.headers))
                    seq = 0
                    async for chunk in response.content.iter_chunked(CHUNK_SIZE):
                        request.ack_seq = seq
                        request.ack = asyncio.get_running_loop().create_future()
                        if use_binary:
                            await send_binary_chunk(ws, BIN_RESPONSE_CHUNK, request_id, epoch, seq, chunk)
                        else:
                            await send(ws, "response_chunk", request_id, epoch, protocol=protocol, seq=seq, data=encode(chunk))
                        if not await asyncio.wait_for(request.ack, IDLE_TIMEOUT):
                            raise ConnectionError()
                        seq += 1
                    await send(ws, "response_end", request_id, epoch, protocol=protocol)
            except asyncio.CancelledError:
                raise
            except Exception:
                try:
                    await send(ws, "error", request_id, epoch, protocol=protocol,
                               error="Worker request failed; outcome unknown")
                except Exception:
                    pass
            finally:
                if jobs.get(request_id) is request:
                    jobs.pop(request_id, None)

        async def receive():
            async for msg in ws:
                last_pong[0] = time.monotonic()
                if msg.type == aiohttp.WSMsgType.BINARY:
                    if not use_binary:
                        raise ValueError("Unexpected binary frame on v1")
                    kind_code, request_id, frame_epoch, seq, payload = unpack_binary_chunk(msg.data)
                    if frame_epoch != epoch or kind_code != BIN_REQUEST_CHUNK:
                        continue
                    request = jobs.get(request_id)
                    if request is None:
                        continue
                    if request.ended or seq != request.expected_seq:
                        raise ValueError("Invalid binary chunk sequence")
                    request.expected_seq += 1
                    request.queue.put_nowait({"seq": seq, "bytes": payload})
                    continue
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
                    raise ValueError("Invalid channel frame")
                frame = json.loads(msg.data)
                if not isinstance(frame, dict) or frame.get("v") not in SUPPORTED_PROTOCOLS:
                    raise ValueError("Invalid channel frame")
                if frame.get("epoch") != epoch:
                    continue
                kind = frame.get("type")
                if kind == "pong_app":
                    if track_rtt and ping_sent_at[0] > 0:
                        self.last_rtt_ms = int(round((time.monotonic() - ping_sent_at[0]) * 1000))
                        self._emit_connected()
                    continue
                if kind == "ping_app":
                    await send(ws, "pong_app", epoch=epoch, protocol=protocol, ts=frame.get("ts"))
                    continue
                if kind == "open_direct_lane":
                    if on_open_direct:
                        on_open_direct(frame.get("laneId"))
                    continue
                if kind == "drain":
                    if on_drain:
                        on_drain()
                    continue
                request_id = frame.get("id")
                if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
                    raise ValueError("Invalid channel request identity")
                request = jobs.get(request_id)
                if kind == "request_start":
                    if request is not None:
                        raise ValueError("Duplicate request identity")
                    if len(jobs) >= MAX_CONCURRENT:
                        await send(ws, "error", request_id, epoch, protocol=protocol,
                                   error="Device concurrency limit reached")
                        continue
                    if (ALLOWED_PATHS.get(frame.get("path")) != frame.get("method") or
                            type(frame.get("length")) is not int or not 0 <= frame["length"] <= 2**63 - 1):
                        raise ValueError("Forbidden local worker destination")
                    request = Request()
                    jobs[request_id] = request
                    request.task = asyncio.create_task(execute(request_id, frame, request))
                elif request is None:
                    continue
                elif kind == "request_chunk":
                    if request.ended or frame.get("seq") != request.expected_seq:
                        raise ValueError("Invalid chunk sequence")
                    decode(frame.get("data"))
                    request.expected_seq += 1
                    request.queue.put_nowait(frame)
                elif kind == "request_end":
                    if request.ended:
                        raise ValueError("Duplicate request end")
                    request.ended = True
                    request.queue.put_nowait(None)
                elif kind == "response_ack":
                    if request.ack and not request.ack.done() and frame.get("seq") == request.ack_seq:
                        request.ack.set_result(True)
                elif kind == "cancel":
                    request.task.cancel()
                else:
                    raise ValueError("Invalid channel frame type")

        async def pinger():
            if not track_rtt or protocol < PROTOCOL_V2:
                return
            while not ws.closed and not self.stop_event.is_set() and (local_stop is None or not local_stop.is_set()):
                await asyncio.sleep(APP_PING_INTERVAL)
                if ws.closed or self.stop_event.is_set() or (local_stop and local_stop.is_set()):
                    return
                if time.monotonic() - last_pong[0] > APP_PING_TIMEOUT + APP_PING_INTERVAL:
                    await ws.close()
                    return
                ping_sent_at[0] = time.monotonic()
                try:
                    await send(ws, "ping_app", epoch=epoch, protocol=protocol, ts=int(time.time() * 1000))
                except Exception:
                    return

        async def wait_stop():
            while not self.stop_event.is_set() and (local_stop is None or not local_stop.is_set()):
                await asyncio.sleep(0.15)

        reader = asyncio.create_task(receive())
        ping_task = asyncio.create_task(pinger())
        stopper = asyncio.create_task(wait_stop())
        try:
            done, _ = await asyncio.wait((reader, stopper), return_when=asyncio.FIRST_COMPLETED)
            if stopper in done and not reader.done():
                # Graceful close: wait briefly for any draining jobs if requested.
                if not ws.closed:
                    await ws.close(code=1000)
            if reader in done:
                await reader
        finally:
            reader.cancel()
            ping_task.cancel()
            stopper.cancel()
            tasks = [r.task for r in jobs.values() if r.task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(reader, ping_task, stopper, *tasks, return_exceptions=True)
            if not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass

    def _spawn_direct_lane(self, session, lane_id: str | None):
        if self.stop_event.is_set():
            return

        async def worker():
            self.direct_lane_count += 1
            self._emit_connected()
            try:
                ws, hello = await self._open_ws(session, "direct", "direct-data", lane_id=lane_id)
                await self._run_lane_loop(session, ws, hello["epoch"], hello["v"], "direct-data")
            except Exception:
                pass
            finally:
                self.direct_lane_count = max(0, self.direct_lane_count - 1)
                if not self.stop_event.is_set():
                    self._emit_connected()

        task = asyncio.create_task(worker())
        self.direct_lane_tasks.add(task)
        task.add_done_callback(self.direct_lane_tasks.discard)

    def _ensure_data_lane(self, session, route: str):
        if self.protocol < PROTOCOL_V2:
            return
        if self.data_lane_task and not self.data_lane_task.done():
            return
        stop_ev = asyncio.Event()
        self.data_lane_stop = stop_ev

        async def loop():
            idx = 0
            while not self.stop_event.is_set() and not stop_ev.is_set():
                try:
                    ws, hello = await self._open_ws(session, route, "data")
                    idx = 0
                    await self._run_lane_loop(session, ws, hello["epoch"], hello["v"], "data", local_stop=stop_ev)
                except aiohttp.WSServerHandshakeError as exc:
                    if exc.status in (401, 403):
                        return
                except Exception:
                    pass
                if self.stop_event.is_set() or stop_ev.is_set():
                    return
                delay = RECONNECT_BACKOFF[min(idx, len(RECONNECT_BACKOFF) - 1)]
                idx += 1
                await asyncio.sleep(delay * random.uniform(0.85, 1.15))

        self.data_lane_task = asyncio.create_task(loop())

    async def _stop_data_lane(self):
        if self.data_lane_stop:
            self.data_lane_stop.set()
        if self.data_lane_task:
            self.data_lane_task.cancel()
            await asyncio.gather(self.data_lane_task, return_exceptions=True)
            self.data_lane_task = None
            self.data_lane_stop = None

    async def _run_control_with_handoff(self, session):
        route = self._desired_route()
        self.current_route_gen = self.route_box.get("generation", 0)
        ws, hello = await self._open_ws(session, route, "control", handoff=False)
        self.epoch = hello["epoch"]
        self.protocol = hello["v"]
        self.active_route = hello.get("route") or route
        self.connected_since = time.time()
        self._emit_connected()
        self._ensure_data_lane(session, self.active_route)

        while not self.stop_event.is_set():
            opened_at = time.monotonic()
            lane_stop = asyncio.Event()
            handoff_requested = [False]
            next_ws_holder = [None]

            def on_open_direct(lane_id):
                self._spawn_direct_lane(session, lane_id)

            loop_task = asyncio.create_task(
                self._run_lane_loop(session, ws, self.epoch, self.protocol, "control",
                                    local_stop=lane_stop, on_open_direct=on_open_direct, track_rtt=True)
            )

            async def watch_handoff():
                nonlocal opened_at
                while not loop_task.done() and not self.stop_event.is_set():
                    await asyncio.sleep(0.4)
                    gen = self.route_box.get("generation", 0)
                    route_changed = gen != self.current_route_gen or self._desired_route() != self.active_route
                    age_refresh = (self.protocol >= PROTOCOL_V2
                                   and (time.monotonic() - opened_at) >= PROACTIVE_HANDOFF_SECONDS)
                    if not (route_changed or age_refresh):
                        continue
                    target_route = self._desired_route()
                    self.current_route_gen = gen
                    try:
                        new_ws, new_hello = await self._open_ws(session, target_route, "control", handoff=True)
                    except aiohttp.WSServerHandshakeError as exc:
                        if exc.status in (401, 403):
                            self.auth_rejected = True
                            lane_stop.set()
                            return
                        if not route_changed:
                            opened_at = time.monotonic() - PROACTIVE_HANDOFF_SECONDS + 120
                            continue
                        await asyncio.sleep(2)
                        continue
                    except Exception:
                        if not route_changed:
                            opened_at = time.monotonic() - PROACTIVE_HANDOFF_SECONDS + 120
                            continue
                        await asyncio.sleep(2)
                        continue
                    next_ws_holder[0] = (new_ws, new_hello, target_route)
                    handoff_requested[0] = True
                    return

            watcher = asyncio.create_task(watch_handoff())
            done, _ = await asyncio.wait((loop_task, watcher), return_when=asyncio.FIRST_COMPLETED)
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

            if handoff_requested[0] and next_ws_holder[0] is not None:
                # Let old socket drain cleanly in background while immediately promoting new socket!
                old_task = loop_task
                self.drain_tasks.add(old_task)
                old_task.add_done_callback(self.drain_tasks.discard)
                new_ws, new_hello, target_route = next_ws_holder[0]
                old_route = self.active_route
                ws = new_ws
                self.epoch = new_hello["epoch"]
                self.protocol = new_hello["v"]
                self.active_route = new_hello.get("route") or target_route
                self._emit_connected()
                if self.active_route != old_route:
                    await self._stop_data_lane()
                    self._ensure_data_lane(session, self.active_route)
                continue

            # Control loop ended (network drop, server close, or stop_event).
            await self._stop_data_lane()
            if not loop_task.done():
                lane_stop.set()
            await asyncio.gather(loop_task, return_exceptions=True)
            if self.auth_rejected:
                raise PermissionError("Device authorization expired")
            return

    async def run(self):
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=IDLE_TIMEOUT)
        connector = aiohttp.TCPConnector(limit=32, enable_cleanup_closed=True, force_close=False)
        backoff_idx = 0
        async with aiohttp.ClientSession(connector=connector, trust_env=False, auto_decompress=False, timeout=timeout) as session:
            while not self.stop_event.is_set():
                _notify(self.on_state, state="connecting", active_route=self._desired_route(),
                        reconnect_count=self.reconnect_count, last_rtt_ms=self.last_rtt_ms)
                started = time.monotonic()
                try:
                    await self._run_control_with_handoff(session)
                    if self.stop_event.is_set():
                        break
                    if time.monotonic() - started >= 5:
                        backoff_idx = 0
                    self.reconnect_count += 1
                    _notify(self.on_state, state="reconnecting", connection_id=self.connection_id,
                            active_route=self._desired_route(), reconnect_count=self.reconnect_count)
                except PermissionError:
                    _notify(self.on_state, state="authorization_rejected", error="Device authorization expired; pair again")
                    return
                except aiohttp.WSServerHandshakeError as exc:
                    if exc.status in (401, 403):
                        _notify(self.on_state, state="authorization_rejected", error="Device authorization expired; pair again")
                        return
                    self.reconnect_count += 1
                    _notify(self.on_state, state="reconnecting", connection_id=self.connection_id,
                            active_route=self._desired_route(), reconnect_count=self.reconnect_count,
                            error="PC channel unavailable; pending calls have unknown outcomes")
                except ValueError:
                    _notify(self.on_state, state="error", error="PC channel identity or configuration rejected")
                    return
                except Exception:
                    if time.monotonic() - started >= 5:
                        backoff_idx = 0
                    self.reconnect_count += 1
                    _notify(self.on_state, state="reconnecting", connection_id=self.connection_id,
                            active_route=self._desired_route(), reconnect_count=self.reconnect_count,
                            error="PC channel disconnected; pending calls have unknown outcomes")
                if self.stop_event.is_set():
                    break
                delay = RECONNECT_BACKOFF[min(backoff_idx, len(RECONNECT_BACKOFF) - 1)] * random.uniform(0.85, 1.15)
                backoff_idx += 1
                steps = max(1, int(delay * 10))
                for _ in range(steps):
                    if self.stop_event.is_set():
                        break
                    await asyncio.sleep(0.1)
            await self._stop_data_lane()
            for t in list(self.direct_lane_tasks | self.drain_tasks):
                t.cancel()
            await asyncio.gather(*(self.direct_lane_tasks | self.drain_tasks), return_exceptions=True)
        _notify(self.on_state, state="stopped")


async def _run(config, stop_event, on_state=None, *, allow_insecure=False, route_box=None):
    sup = _Supervisor(config, stop_event, on_state, allow_insecure=allow_insecure, route_box=route_box)
    await sup.run()


def run(config: dict, stop_event: threading.Event, on_state=None, *, route_box=None):
    asyncio.run(_run(config, stop_event, on_state, route_box=route_box))
