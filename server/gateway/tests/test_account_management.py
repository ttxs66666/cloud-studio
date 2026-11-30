"""End-to-end tests for Cloud Studio account management, invites, password change, and studio lifecycle API."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

from aiohttp.test_utils import AioHTTPTestCase

GATEWAY_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(GATEWAY_DIR))

from account_store import make_password_hash
from gateway import create_app


class AccountManagementApiTests(AioHTTPTestCase):
    async def get_application(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.inv_path = root / "inventory.json"
        self.inv_path.write_text(
            json.dumps(
                {
                    "updatedAt": int(__import__("time").time() * 1000),
                    "instances": [
                        {"id": "primary-orca", "name": "主工作室", "kind": "orca", "isolation": "shared"},
                        {"id": "i-0123456789abcdef01234567-t3", "name": "测试 T3", "kind": "t3", "isolation": "isolated", "managed": True, "serviceState": "running"},
                    ],
                    "agents": [],
                    "devices": [],
                }
            ),
            encoding="utf-8",
        )
        self.manager_calls = []

        async def fake_manager(account, action, params):
            self.manager_calls.append((account, action, params))
            if action == "preview":
                kind = params.get("kind", "orca")
                return {
                    "ok": True,
                    "result": {
                        "name": params["name"],
                        "kind": kind,
                        "existingTemplateChecks": {
                            "diskHeadroom": True,
                            "memoryHeadroom": True,
                            "templateFiles": True,
                            "exitGuard": True,
                            "egressSocket": True,
                            "accountGateway": True,
                        },
                        "volumeBytes": 8 * 1024**3,
                        "memoryLimitBytes": 2 * 1024**3,
                        "diskFreeBytes": 40 * 1024**3,
                        "memoryAvailableBytes": 6 * 1024**3,
                    },
                }
            if action in ("start", "stop", "restart", "destroy"):
                status = {"start": "running", "restart": "running", "stop": "stopped", "destroy": "destroyed"}[action]
                return {"ok": True, "result": {"instanceId": params["instanceId"], "action": action, "status": status}}
            return {"ok": True, "result": {"jobs": []}}

        self.config = {
            "listenHost": "127.0.0.1",
            "listenPort": 18468,
            "authOrigin": "https://studio.example.com",
            "database": str(root / "gateway.sqlite3"),
            "inventorySnapshot": str(self.inv_path),
            "adminAccounts": ["admin"],
            "instances": {
                "primary": {
                    "origin": "https://studio.example.com",
                    "displayName": "主工作室",
                    "accessUpstream": "http://127.0.0.1:18338",
                    "relayUpstream": "http://127.0.0.1:18348",
                    "internalInvite": "internal-invite-placeholder-1234567890",
                    "internalRegistrationKey": "internal-reg-placeholder-1234567890",
                }
            },
            "accounts": [
                {
                    "accountId": "admin",
                    "username": "admin",
                    "displayName": "管理员",
                    "passwordHash": make_password_hash("AdminPass!1234"),
                    "instanceId": "primary",
                    "role": "admin",
                    "protected": True,
                }
            ],
        }
        return create_app(self.config, manager_caller=fake_manager)

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self.tmpdir.cleanup()

    def _headers(self, token=None):
        h = {"Host": "studio.example.com", "Origin": "https://studio.example.com"}
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    async def _login(self, username, password):
        inst_id = str(uuid.uuid4())
        resp = await self.client.post(
            "/_tenant/login",
            headers=self._headers(),
            json={"username": username, "password": password, "installationId": inst_id},
        )
        return resp.status, await resp.json(), inst_id

    async def test_full_account_lifecycle_invites_and_rbac(self):
        # 1. Admin login returns admin capability flags
        st, body, _ = await self._login("admin", "AdminPass!1234")
        self.assertEqual(st, 200)
        self.assertTrue(body["profile"]["canManageAccounts"])
        self.assertTrue(body["profile"]["canCreateIsolatedInstance"])
        admin_token = body["profile"]["accessToken"]

        # 2. Admin lists accounts & cannot disable last admin
        r = await self.client.get("/_access/accounts", headers=self._headers(admin_token))
        self.assertEqual(r.status, 200)
        data = await r.json()
        self.assertEqual(len(data["accounts"]), 1)

        r_bad = await self.client.patch("/_access/accounts/admin", headers=self._headers(admin_token), json={"enabled": False})
        self.assertEqual(r_bad.status, 409)

        # 3. Admin creates a member account
        r_create = await self.client.post(
            "/_access/accounts",
            headers=self._headers(admin_token),
            json={"username": "alice", "displayName": "Alice", "password": "AlicePass!1234", "instanceId": "primary", "role": "member"},
        )
        self.assertEqual(r_create.status, 201)
        alice = (await r_create.json())["account"]
        alice_id = alice["accountId"]

        # 4. Member logs in, cannot access admin endpoints (403)
        st, a_body, _ = await self._login("alice", "AlicePass!1234")
        self.assertEqual(st, 200)
        self.assertFalse(a_body["profile"]["canManageAccounts"])
        alice_token = a_body["profile"]["accessToken"]
        r_forbid = await self.client.get("/_access/accounts", headers=self._headers(alice_token))
        self.assertEqual(r_forbid.status, 403)

        # 5. Member changes own password
        r_pw = await self.client.post(
            "/_access/account-password",
            headers=self._headers(alice_token),
            json={"currentPassword": "AlicePass!1234", "newPassword": "AliceNewPass!5678"},
        )
        self.assertEqual(r_pw.status, 200)
        st_old, _, _ = await self._login("alice", "AlicePass!1234")
        self.assertEqual(st_old, 403)
        st_new, a_body2, _ = await self._login("alice", "AliceNewPass!5678")
        self.assertEqual(st_new, 200)
        alice_token2 = a_body2["profile"]["accessToken"]

        # 6. Admin resets member password with auto-generated password -> old token invalidated
        r_rst = await self.client.post(
            f"/_access/accounts/{alice_id}/reset-password",
            headers=self._headers(admin_token),
            json={"generate": True},
        )
        self.assertEqual(r_rst.status, 200)
        gen_pw = (await r_rst.json())["generatedPassword"]
        self.assertGreaterEqual(len(gen_pw), 12)
        r_revoked = await self.client.get("/_access/account-profile", headers=self._headers(alice_token2))
        self.assertEqual(r_revoked.status, 401)
        st_gen, _, _ = await self._login("alice", gen_pw)
        self.assertEqual(st_gen, 200)

        # 7. Admin creates one-time invite -> new user registers -> second redemption rejected
        r_inv = await self.client.post(
            "/_access/accounts/invites",
            headers=self._headers(admin_token),
            json={"instanceId": "primary", "role": "member", "ttlHours": 12, "note": "给新成员"},
        )
        self.assertEqual(r_inv.status, 201)
        inv_code = (await r_inv.json())["inviteCode"]

        r_reg = await self.client.post(
            "/_tenant/register",
            headers=self._headers(),
            json={
                "inviteCode": inv_code,
                "username": "bob",
                "displayName": "Bob",
                "password": "BobPassword!1234",
                "installationId": str(uuid.uuid4()),
            },
        )
        self.assertEqual(r_reg.status, 201)
        bob_body = await r_reg.json()
        self.assertEqual(bob_body["profile"]["username"], "bob")

        r_reg2 = await self.client.post(
            "/_tenant/register",
            headers=self._headers(),
            json={
                "inviteCode": inv_code,
                "username": "bob2",
                "displayName": "Bob2",
                "password": "BobPassword!1234",
                "installationId": str(uuid.uuid4()),
            },
        )
        self.assertEqual(r_reg2.status, 403)

        # 8. Admin tests both Orca and T3 preview + lifecycle stop/start/destroy via instance-creation API
        for kind in ("orca", "t3"):
            r_pre = await self.client.post(
                "/_access/account-profile?view=instance-creation",
                headers=self._headers(admin_token),
                json={"action": "preview", "params": {"name": f"工作室-{kind}", "kind": kind}},
            )
            self.assertEqual(r_pre.status, 200)
            self.assertEqual((await r_pre.json())["kind"], kind)

        for act, expected in (("stop", "stopped"), ("start", "running"), ("restart", "running"), ("destroy", "destroyed")):
            r_lc = await self.client.post(
                "/_access/account-profile?view=instance-creation",
                headers=self._headers(admin_token),
                json={"action": act, "params": {"instanceId": "i-0123456789abcdef01234567-t3"}},
            )
            self.assertEqual(r_lc.status, 200)
            self.assertEqual((await r_lc.json())["status"], expected)

        # 9. Admin deletes alice account
        r_del = await self.client.delete(f"/_access/accounts/{alice_id}", headers=self._headers(admin_token))
        self.assertEqual(r_del.status, 200)


if __name__ == "__main__":
    unittest.main()
