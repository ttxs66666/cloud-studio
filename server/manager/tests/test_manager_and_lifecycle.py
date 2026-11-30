"""Unit tests for Cloud Studio one-click Orca/T3 provisioning & lifecycle management."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import ManagerConfig
from inventory_collector import parse_catalog
from lifecycle import InstanceLifecycle, LifecycleError
from manager_service import Manager
from provision_jobs import ProvisionConflict, ProvisionState


class ManagerAndLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.private_root = self.root / "isolated"
        self.enabled_dir = self.root / "enabled.d"
        self.units_dir = self.root / "systemd"
        self.state_root = self.root / "varlib"
        self.catalog_file = self.root / "catalog.json"
        for d in (self.private_root, self.enabled_dir, self.units_dir, self.state_root):
            d.mkdir(parents=True, exist_ok=True)
        self.catalog_data = {
            "version": 1,
            "instances": [
                {
                    "id": "primary-orca",
                    "name": "主工作室",
                    "kind": "orca",
                    "isolation": "shared",
                    "tenant": "primary",
                    "relay": "unconfigured",
                }
            ],
            "agents": [],
        }
        self.catalog_file.write_text(json.dumps(self.catalog_data, ensure_ascii=False), encoding="utf-8")
        self.cfg = ManagerConfig(
            private_root=self.private_root,
            enabled_dir=self.enabled_dir,
            systemd_units_dir=self.units_dir,
            managed_state_root=self.state_root,
            catalog_file=self.catalog_file,
            tenant_limit=3,
        )
        self.commands: list[list[str]] = []
        self.unit_states: dict[str, str] = {}

        def fake_run(argv, *, timeout=30):
            self.commands.append(list(argv))
            if "is-active" in argv:
                unit = argv[-1]
                st = self.unit_states.get(unit, "inactive")
                return subprocess.CompletedProcess(argv, 0 if st == "active" else 3, stdout=st + "\n", stderr="")
            if "start" in argv or "restart" in argv:
                unit = argv[-1]
                if unit.endswith(".service"):
                    self.unit_states[unit] = "active"
            elif "stop" in argv:
                unit = argv[-1]
                if unit.endswith(".service"):
                    self.unit_states[unit] = "inactive"
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        self.disabled_t3_ports: list[tuple[str, int]] = []
        self.lifecycle = InstanceLifecycle(
            cfg=self.cfg,
            run_cmd=fake_run,
            disable_t3_reply=lambda slug, port: self.disabled_t3_ports.append((slug, port)),
        )
        self.applied: list[tuple[str, str, str]] = []
        self.t3_ports_free = 2
        self.manager = Manager(
            self.root / "jobs.sqlite3",
            lambda: json.loads(self.catalog_file.read_text(encoding="utf-8")),
            lambda: ["admin"],
            lambda kind="orca": {
                "existingTemplateChecks": {
                    "diskHeadroom": True,
                    "memoryHeadroom": True,
                    "templateFiles": True,
                    "exitGuard": True,
                    "egressSocket": True,
                    "accountGateway": True,
                },
                "volumeBytes": self.cfg.volume_bytes,
                "memoryLimitBytes": self.cfg.memory_limit_bytes,
                "diskFreeBytes": self.cfg.min_free_bytes * 2,
                "memoryAvailableBytes": self.cfg.memory_limit_bytes * 4,
            },
            self._fake_apply,
            port_capacity=lambda: self.t3_ports_free,
            lifecycle=self.lifecycle,
            cfg=self.cfg,
        )

    def tearDown(self):
        self.tmpdir.cleanup()

    def _fake_apply(self, job, password_hash):
        self.applied.append((job.slug, job.plan.kind, password_hash))
        slug, kind = job.slug, job.plan.kind
        rec_dir = self.private_root / slug
        rec_dir.mkdir(parents=True, exist_ok=True)
        record = {"version": 1, "slug": slug, "name": job.plan.name, "kind": kind, "uid": 30001}
        if kind == "t3":
            record["public_port"] = 28443
            self.t3_ports_free -= 1
        (rec_dir / "record.json").write_text(json.dumps(record), encoding="utf-8")
        (self.enabled_dir / f"{slug}.json").write_text(json.dumps({"instanceId": slug}), encoding="utf-8")
        unit = f"orca-tenant-{slug}.service"
        (self.units_dir / unit).write_text("[Unit]\n", encoding="utf-8")
        self.unit_states[unit] = "active"
        doc = json.loads(self.catalog_file.read_text(encoding="utf-8"))
        doc["instances"].append(
            {
                "id": f"{slug}-{kind}",
                "name": job.plan.name,
                "kind": kind,
                "isolation": "isolated",
                "tenant": slug,
                "relay": "registered",
            }
        )
        self.catalog_file.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def test_preview_and_create_both_orca_and_t3(self):
        # Non-admin rejected
        with self.assertRaises(PermissionError):
            self.manager.process("alice", "preview", {"name": "研发室", "kind": "orca"})

        # Preview Orca
        p_orca = self.manager.process("admin", "preview", {"name": "研发室 Orca", "kind": "orca"})
        self.assertEqual(p_orca["kind"], "orca")
        self.assertTrue(p_orca["existingTemplateChecks"]["templateFiles"])

        # Preview T3
        p_t3 = self.manager.process("admin", "preview", {"name": "研发室 T3", "kind": "t3"})
        self.assertEqual(p_t3["kind"], "t3")

        # Create Orca + idempotency replay
        rid1 = uuid.uuid4().hex
        j1 = self.manager.process(
            "admin", "create", {"name": "研发室 Orca", "kind": "orca", "requestId": rid1, "password": "StudioPassword!123"}
        )
        self.assertEqual(j1["kind"], "orca")
        self.assertTrue(j1["instanceId"].endswith("-orca"))
        j1_dup = self.manager.process(
            "admin", "create", {"name": "研发室 Orca", "kind": "orca", "requestId": rid1, "password": "StudioPassword!123"}
        )
        self.assertEqual(j1_dup["operationId"], j1["operationId"])

        # Execute Orca job
        claim1 = self.manager.store.claim_next_job(executor_id="test")
        self.manager.execute(claim1)
        self.assertEqual(self.manager.process("admin", "status", {"operationId": j1["operationId"]})["state"], "succeeded")

        # Create & execute T3 job
        rid2 = uuid.uuid4().hex
        j2 = self.manager.process(
            "admin", "create", {"name": "研发室 T3", "kind": "t3", "requestId": rid2, "password": "StudioPassword!456"}
        )
        self.assertEqual(j2["kind"], "t3")
        self.assertTrue(j2["instanceId"].endswith("-t3"))
        claim2 = self.manager.store.claim_next_job(executor_id="test")
        self.manager.execute(claim2)

        # Catalog parses generically without hardcoded personal/trial rows
        doc = json.loads(self.catalog_file.read_text(encoding="utf-8"))
        instances, _ = parse_catalog(doc, managed_root=self.state_root)
        self.assertEqual(len(instances), 3)
        by_id = {inst.id: inst for inst in instances}
        self.assertFalse(by_id["primary-orca"].managed)
        self.assertTrue(by_id[j1["instanceId"]].managed)
        self.assertTrue(by_id[j2["instanceId"]].managed)

        # Lifecycle: refuse unmanaged primary instance!
        with self.assertRaises(LifecycleError) as ctx:
            self.manager.process("admin", "destroy", {"instanceId": "primary-orca"})
        self.assertEqual(ctx.exception.status, 403)

        # Lifecycle: stop, start, restart managed Orca
        res_stop = self.manager.process("admin", "stop", {"instanceId": j1["instanceId"]})
        self.assertEqual(res_stop["serviceState"], "inactive")
        res_start = self.manager.process("admin", "start", {"instanceId": j1["instanceId"]})
        self.assertEqual(res_start["serviceState"], "active")
        res_restart = self.manager.process("admin", "restart", {"instanceId": j1["instanceId"]})
        self.assertEqual(res_restart["serviceState"], "active")

        # Lifecycle: destroy managed T3 cleans up enabled.d, catalog, reply rules & frees name/quota!
        res_destroy = self.manager.process("admin", "destroy", {"instanceId": j2["instanceId"]})
        self.assertTrue(res_destroy["destroyed"])
        self.assertFalse((self.enabled_dir / f"{j2['username']}.json").exists())
        self.assertEqual(self.disabled_t3_ports, [(j2["username"], 28443)])
        doc_after = json.loads(self.catalog_file.read_text(encoding="utf-8"))
        self.assertNotIn(j2["instanceId"], [row["id"] for row in doc_after["instances"]])

        # Freed name can be reused!
        p_reuse = self.manager.process("admin", "preview", {"name": "研发室 T3", "kind": "orca"})
        self.assertEqual(p_reuse["name"], "研发室 T3")

    def test_t3_port_exhaustion_does_not_block_orca(self):
        self.t3_ports_free = 0
        with self.assertRaises(ProvisionConflict):
            self.manager.process("admin", "preview", {"name": "新 T3", "kind": "t3"})
        # Orca does NOT need a dedicated T3 port and still succeeds!
        p_orca = self.manager.process("admin", "preview", {"name": "新 Orca", "kind": "orca"})
        self.assertEqual(p_orca["kind"], "orca")


if __name__ == "__main__":
    unittest.main()
