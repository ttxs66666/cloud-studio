"""Selection and authorization tests using an in-memory worker and temp registry."""

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import control_auth
import device_routing as routing


_SPEC = importlib.util.spec_from_file_location(
    "orca_local_control_gate", Path(__file__).resolve().parents[2] / "local-backend" / "app" / "control_gate.py"
)
_WORKER_CONTROL = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_WORKER_CONTROL)


class Denied(Exception):
    pass


class FakeAuthenticator:
    configured = True
    locked = False

    def __init__(self):
        self.attempts = 0
        self.used = False

    def verify(self, code, *, eligible):
        self.attempts += 1
        if eligible and not self.used and code == "012345":
            self.used = True
            return True
        return False


class FakeRPC:
    def __init__(self):
        self.calls = []
        self.gates = {}
        self.proofs = {}

    def add_device(self, device_id, mode):
        gate = _WORKER_CONTROL.ControlGate(Denied, FakeAuthenticator(), mode)
        gate.transport("test-transport")
        self.gates[device_id] = gate
        return gate

    def __call__(self, method, params):
        device_id = routing.current()["device_id"]
        self.calls.append((device_id, method))
        gate = self.gates[device_id]
        proof = control_auth.proof()
        self.proofs[device_id] = proof
        request = (gate.identity(routing.session_id(), proof), gate.connection_id, gate.generation)
        if method == "control_status":
            try:
                gate.require(*request, claim=False)
            except Denied:
                return {**gate.status(), "authorized": False}
            return {**gate.status(), "authorized": True}
        if method == "pair_control":
            return gate.pair(params["code"], *request, "test agent")
        gate.require(*request, claim=True)
        if method == "get_context":
            return {"workspace": f"C:/fake/{device_id}"}
        raise AssertionError(f"Unexpected RPC {method}")


class DeviceChoiceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.regfile = self.root / "registry.json"
        self.selections = self.root / "selections"
        self.session = uuid.uuid4().hex
        environment = patch.dict(os.environ, {
            "ORCA_PC_REGISTRY": str(self.regfile),
            "ORCA_PC_SELECTIONS": str(self.selections),
            "ORCA_LOCAL_CONTEXT": json.dumps({"session": self.session}),
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.rows = {}
        self.rpc = FakeRPC()
        self.write_registry()

    def write_registry(self):
        self.regfile.write_text(json.dumps({"devices": list(self.rows.values())}), encoding="utf-8")

    def add(self, device_id, *, online=True, mode="off"):
        self.rows[device_id] = {
            "device_id": device_id, "display_name": f"PC {device_id}",
            "port": 47800 + len(self.rows), "token_file": str(self.root / f"private-{device_id}.token"),
            "online": online, "epoch": 1,
        }
        self.write_registry()
        return self.rpc.add_device(device_id, mode)

    def test_empty_and_offline_sole_registrations_make_no_worker_calls(self):
        self.assertEqual(routing.list_devices(), {
            "devices": [], "selected_device": None, "selection_required": False,
        })
        self.assertEqual(list(self.selections.glob("*.json")), [])
        with self.assertRaisesRegex(routing.RoutingError, "No PCs are registered"):
            routing.connect(rpc=self.rpc)
        self.add("offline", online=False)
        self.assertFalse(routing.list_devices()["selection_required"])
        with self.assertRaisesRegex(routing.RoutingError, "registered PC is offline"):
            with routing.authorized_operation(self.rpc):
                self.fail("offline device was routed")
        self.assertIsNone(routing.list_devices()["selected_device"])
        self.assertEqual(self.rpc.calls, [])

    def test_sole_online_pc_claims_off_and_preserves_proof_through_reconnect(self):
        gate = self.add("only")
        self.assertIsNone(routing.list_devices()["selected_device"])
        with routing.authorized_operation(self.rpc):
            self.assertEqual(routing.current()["device_id"], "only")
            proof = control_auth.proof()
            task = routing.bind_tasks({"task_id": "worker-task"})["task_id"]
        self.assertEqual(self.rpc.calls, [("only", "control_status"), ("only", "get_context")])
        self.rows["only"]["epoch"] = 2
        self.write_registry()
        gate.transport("replacement-transport")
        with routing.authorized_operation(self.rpc):
            self.assertEqual(routing.current()["epoch"], 2)
            self.assertEqual(control_auth.proof(), proof)
            self.assertEqual(routing.task_params({"task_id": task}), {"task_id": "worker-task"})
        self.assertEqual(self.rpc.calls[-1], ("only", "control_status"))
        self.assertEqual(routing.list_devices()["selected_device"], {
            "device_id": "only", "display_name": "PC only", "online": True, "epoch": 2,
        })
        self.assertNotIn("token", json.dumps(routing.list_devices()))

    def test_multiple_registrations_require_exact_id_even_with_one_online(self):
        self.add("a")
        self.add("b", online=False)
        self.assertTrue(routing.list_devices()["selection_required"])
        with self.assertRaisesRegex(routing.RoutingError, "Multiple PCs are registered"):
            with routing.authorized_operation(self.rpc):
                self.fail("multi-PC operation guessed a device")
        with self.assertRaisesRegex(routing.RoutingError, "Multiple PCs are registered"):
            routing.connect(code="012345", rpc=self.rpc)
        with self.assertRaisesRegex(routing.RoutingError, "That PC is offline"):
            routing.connect("b", rpc=self.rpc)
        self.assertEqual(self.rpc.calls, [])
        result = routing.connect("a", rpc=self.rpc)
        self.assertTrue(result["authorized"])
        self.assertEqual(result["context"]["workspace"], "C:/fake/a")

    def test_removed_or_offline_selection_never_falls_back_to_remaining_pc(self):
        self.add("a")
        self.add("b")
        routing.connect("a", rpc=self.rpc)
        self.rpc.calls.clear()
        self.rows["a"]["online"] = False
        self.write_registry()
        with self.assertRaisesRegex(routing.RoutingError, "selected PC is offline"):
            with routing.authorized_operation(self.rpc):
                self.fail("offline selected PC was replaced")
        self.rows.pop("a")
        self.write_registry()
        self.assertFalse(routing.list_devices()["selected_device"]["online"])
        with self.assertRaisesRegex(routing.RoutingError, "selected PC is offline"):
            routing.connect(rpc=self.rpc)
        self.assertEqual(self.rpc.calls, [])
        self.assertEqual(routing.connect("b", rpc=self.rpc)["selected_device"]["device_id"], "b")

    def test_otp_is_explicit_device_bound_and_idempotent(self):
        a = self.add("a", mode="totp")
        b = self.add("b", mode="totp")
        selected = routing.connect("a", rpc=self.rpc)
        self.assertEqual(selected["action"], "totp_required")
        self.assertEqual(self.rpc.calls, [("a", "control_status")])
        with self.assertRaisesRegex(routing.RoutingError, "six-digit authenticator"):
            with routing.authorized_operation(self.rpc):
                self.fail("unauthorized protected operation started")
        with self.assertRaises(Denied):
            routing.connect(code="654321", rpc=self.rpc)
        self.assertEqual(a.store.attempts, 1)
        self.assertFalse(routing.control_status(rpc=self.rpc)["authorized"])
        result = routing.connect(code="012345", rpc=self.rpc)
        self.assertTrue(result["authorized"])
        proof_a = self.rpc.proofs["a"]
        self.assertNotIn("012345", json.dumps(result))
        self.assertNotIn(proof_a, json.dumps(result))
        with routing.operation():
            task = routing.bind_tasks({"task_id": "task-a"})["task_id"]
        self.assertTrue(routing.connect("a", "012345", rpc=self.rpc)["authorized"])
        self.assertEqual(a.store.attempts, 2)
        self.assertEqual(self.rpc.proofs["a"], proof_a)
        self.assertFalse(routing.connect("b", rpc=self.rpc)["authorized"])
        self.assertNotEqual(self.rpc.proofs["b"], proof_a)
        self.assertEqual(b.store.attempts, 0)
        with routing.operation():
            with self.assertRaises(routing.RoutingError):
                routing.task_params({"task_id": task})
        self.assertTrue(routing.connect("a", rpc=self.rpc)["authorized"])
        with routing.operation():
            self.assertEqual(routing.task_params({"task_id": task}), {"task_id": "task-a"})
        self.assertTrue(all(proof_a not in item.read_text(encoding="utf-8")
                            for item in self.selections.glob("*.json")))

    def test_hybrid_local_consent_and_off_pause_remain_owned_by_worker(self):
        self.add("a", mode="hybrid").set_local_access(True)
        b = self.add("b")
        b.set_local_access(False)
        selected = routing.connect("a", code="012345", rpc=self.rpc)
        self.assertEqual(selected["authorization_source"], "local")
        self.assertNotIn(("a", "pair_control"), self.rpc.calls)
        pending = routing.connect("b", code="012345", rpc=self.rpc)
        self.assertEqual(pending["action"], "local_enable_required")
        self.assertFalse(pending["authorized"])
        self.assertEqual(self.rpc.calls[-1], ("b", "control_status"))
        with self.assertRaisesRegex(routing.RoutingError, "Control is paused"):
            with routing.authorized_operation(self.rpc):
                self.fail("paused local device allowed work")
        b.set_local_access(True)
        self.assertTrue(routing.connect(rpc=self.rpc)["authorized"])

    def test_endpoint_change_requires_explicit_confirmation(self):
        self.add("only")
        routing.connect(rpc=self.rpc)
        self.rows["only"]["port"] += 1
        self.write_registry()
        self.rpc.calls.clear()
        with self.assertRaisesRegex(routing.RoutingError, "endpoint changed"):
            routing.connect(rpc=self.rpc)
        self.assertEqual(self.rpc.calls, [])
        self.assertTrue(routing.connect("only", rpc=self.rpc)["authorized"])


if __name__ == "__main__":
    unittest.main()
