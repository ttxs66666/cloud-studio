"""Unit tests for Cloud Studio PC Bridge Protocol v2 relay & client transport."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import unittest

from aiohttp import ClientSession, web

RELAY_DIR = Path(__file__).resolve().parents[1]
if str(RELAY_DIR) not in sys.path:
    sys.path.insert(0, str(RELAY_DIR))

import client_transport
import common
import server as relay_server


class RelayV2Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmpdir.name)
        self.reg_key = secrets.token_urlsafe(32)
        (self.state_dir / "registration-key.sha256").write_text(
            hashlib.sha256(self.reg_key.encode("ascii")).hexdigest() + "\n", encoding="utf-8"
        )
        self.store = relay_server.Store(self.state_dir, first_port=48100)
        self.relay_app = relay_server.create_app(self.store, channel_id="orca")
        self.relay = self.relay_app[relay_server.RELAY_KEY]
        self.relay_runner = web.AppRunner(self.relay_app)
        await self.relay_runner.setup()
        self.relay_site = web.TCPSite(self.relay_runner, "127.0.0.1", 0)
        await self.relay_site.start()
        self.relay_port = self.relay_site._server.sockets[0].getsockname()[1]
        self.relay_origin = f"http://127.0.0.1:{self.relay_port}"

        # Mock Windows local worker HTTP server
        self.local_token = secrets.token_urlsafe(32)
        self.local_app = web.Application()
        self.local_app.router.add_get("/health", self._local_health)
        self.local_app.router.add_post("/rpc", self._local_rpc)
        self.local_app.router.add_post("/stream/write", self._local_stream_write)
        self.local_app.router.add_post("/stream/read", self._local_stream_read)
        self.local_runner = web.AppRunner(self.local_app)
        await self.local_runner.setup()
        self.local_site = web.TCPSite(self.local_runner, "127.0.0.1", 0)
        await self.local_site.start()
        self.local_port = self.local_site._server.sockets[0].getsockname()[1]
        self.stream_payload = b"CloudStudioV2BinaryPayload-" * 4000  # ~108 KB

    async def asyncTearDown(self):
        await self.relay.close()
        await self.relay_runner.cleanup()
        await self.local_runner.cleanup()
        self.tmpdir.cleanup()

    async def _local_health(self, request):
        return web.json_response({"ok": True, "protocol": 1, "platform": "windows"})

    async def _local_rpc(self, request):
        if request.headers.get("Authorization") != f"Bearer {self.local_token}":
            return web.json_response({"ok": False}, status=403)
        body = await request.json()
        return web.json_response({"ok": True, "echo": body.get("method"), "params": body.get("params")})

    async def _local_stream_write(self, request):
        raw = await request.read()
        return web.json_response({"ok": True, "receivedBytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})

    async def _local_stream_read(self, request):
        return web.Response(body=self.stream_payload, status=200, content_type="application/octet-stream")

    async def test_binary_framing_roundtrip(self):
        req_id = "a" * 32
        frame = common.pack_binary_chunk(common.BIN_REQUEST_CHUNK, req_id, 7, 42, b"hello-v2")
        msg_type, dec_id, epoch, seq, data = common.unpack_binary_chunk(frame)
        self.assertEqual((msg_type, dec_id, epoch, seq, data), (common.BIN_REQUEST_CHUNK, req_id, 7, 42, b"hello-v2"))

    async def test_register_connect_dual_lane_rpc_and_binary_stream(self):
        device_token = secrets.token_urlsafe(32)
        reg = await client_transport._register_device(
            self.relay_origin,
            self.reg_key,
            "11111111-1111-4111-8111-111111111111",
            "Dev-PC",
            device_token,
            allow_insecure=True,
        )
        device_id = reg["deviceId"]

        stop_event = threading.Event()
        events: list[dict] = []
        ready = asyncio.Event()
        loop = asyncio.get_running_loop()

        def on_state(ev):
            events.append(ev)
            if ev.get("state") == "connected":
                loop.call_soon_threadsafe(ready.set)

        cfg = {
            "base_url": self.relay_origin,
            "route_mode": "direct",
            "allow_insecure": True,
            "device_id": device_id,
            "device_token": device_token,
            "local_port": self.local_port,
            "local_token": self.local_token,
            "relay_prefix": "/_pc",
        }
        worker_thread = threading.Thread(
            target=lambda: asyncio.run(client_transport._run(cfg, stop_event, on_state, allow_insecure=True)),
            daemon=True,
        )
        worker_thread.start()
        try:
            await asyncio.wait_for(ready.wait(), timeout=10)
            # Wait briefly for data lane registration & local proxy port publication
            for _ in range(40):
                registry = json.loads((self.state_dir / "registry.json").read_text(encoding="utf-8"))
                if registry["devices"] and registry["devices"][0]["online"]:
                    break
                await asyncio.sleep(0.05)
            row = registry["devices"][0]
            self.assertTrue(row["online"])
            self.assertEqual(row["device_id"], device_id)
            proxy_url = f"http://127.0.0.1:{row['port']}"
            proxy_token = Path(row["token_file"]).read_text(encoding="ascii").strip()
            epoch = row["epoch"]

            async with ClientSession() as http:
                hdrs = {"Authorization": f"Bearer {proxy_token}", "X-Orca-PC-Epoch": str(epoch)}
                # Control lane RPC
                async with http.post(f"{proxy_url}/rpc", headers=hdrs, json={"method": "ping", "params": {"x": 1}}) as r:
                    self.assertEqual(r.status, 200)
                    body = await r.json()
                    self.assertEqual(body["echo"], "ping")

                # Data lane binary streaming upload
                up_blob = b"UPLOAD-CHUNK-" * 5000
                async with http.post(f"{proxy_url}/stream/write", headers={**hdrs, "X-Orca-Route-Prefer": "direct"}, data=up_blob) as r:
                    self.assertEqual(r.status, 200)
                    body = await r.json()
                    self.assertEqual(body["receivedBytes"], len(up_blob))
                    self.assertEqual(body["sha256"], hashlib.sha256(up_blob).hexdigest())

                # Data lane binary streaming download
                async with http.post(f"{proxy_url}/stream/read", headers={**hdrs, "X-Orca-Route-Prefer": "direct"}, data=b"{}") as r:
                    self.assertEqual(r.status, 200)
                    downloaded = await r.read()
                    self.assertEqual(downloaded, self.stream_payload)
        finally:
            stop_event.set()
            worker_thread.join(timeout=8)


if __name__ == "__main__":
    unittest.main()
