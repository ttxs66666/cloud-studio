"""Verify the facade using temporary files and in-process fake transport only."""

from contextlib import contextmanager
import base64
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pc_operations as pc

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "local-backend" / "app"))
from file_tools import FileTools


_IMAGE = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+hz2sAAAAASUVORK5CYII=")
_WINDOWS_WORKSPACE = PureWindowsPath(r"W:\project")


class PcOperationsTests(unittest.TestCase):
    def setUp(self):
        project = self.enterContext(tempfile.TemporaryDirectory())
        self.folder = Path(project)
        self.files = FileTools(project)
        self.row = {"device_id": "pc-a", "epoch": 1}
        self.state = {"tasks": {}}
        self.calls = []
        self.responses = {}
        self.enterContext(patch.dict(os.environ, {
            "ORCA_LOCAL_CONTEXT": json.dumps({"session": "test-session", "project": "test-project"}),
            # The curated shell delegates default cwd to the Windows project.
            "WINDOWS_BRIDGE_WORKSPACE": "D:\\wrong-default",
        }))
        self.enterContext(patch.object(pc.bridge.routing, "current", lambda: self.row))
        self.enterContext(patch.object(pc.bridge, "_rpc", self.fake_rpc))
        self.enterContext(patch.object(pc, "_READ_DIGESTS", pc.OrderedDict()))
        self.enterContext(self.routing_context())

    @contextmanager
    def routing_context(self):
        token = pc.bridge.routing._active.set({"state": self.state, "selected": self.row})
        try:
            yield
        finally:
            pc.bridge.routing._active.reset(token)

    def fake_rpc(self, method, params, *, timeout=60):
        try:
            params = pc.bridge.routing.task_params(params)
        except pc.bridge.routing.RoutingError as error:
            raise pc.bridge.BridgeError(str(error)) from None
        self.calls.append((method, params, timeout))
        if method in self.responses:
            result = self.responses[method]
            if isinstance(result, Exception):
                raise result
        elif method == "execute_command" and params.get("command") == pc._SEARCH_SCRIPT:
            result = self.run_search_fixture(params)
        else:
            try:
                params = dict(params)
                if params.get("path") is not None:
                    windows_path = PureWindowsPath(params["path"])
                    if windows_path.is_absolute():
                        params["path"] = str(self.folder.joinpath(*windows_path.relative_to(_WINDOWS_WORKSPACE).parts))
                    else:
                        params["path"] = str(Path(*windows_path.parts))
                result = getattr(self.files, method)(**params)
            except (OSError, ValueError) as error:
                raise pc.bridge.BridgeError(str(error)) from None
            if method == "read_file":
                result["path"] = str(_WINDOWS_WORKSPACE.joinpath(*Path(result["path"]).relative_to(self.folder).parts))
        return pc.bridge.routing.bind_tasks(result)

    def run_search_fixture(self, params):
        powershell = shutil.which("powershell.exe")
        if powershell is None:
            self.skipTest("Windows PowerShell is required to verify the PC search implementation")
        from base_worker import powershell_args

        # Execute only the fixed read-only search routine, using this test's temporary directory.
        command = powershell_args(params["command"])
        command[0] = powershell
        run = subprocess.run(command,
                             cwd=self.folder, env={**os.environ, **params["env"]}, capture_output=True,
                             timeout=12, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return {"stdout": run.stdout.decode("utf-8"), "stderr": run.stderr.decode("utf-8", errors="replace"),
                "exit_code": run.returncode, "truncated": False}

    def make_file(self, relative_path, content):
        path = self.folder / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
        return str(path)

    def test_list_uses_bounded_windows_primitive(self):
        self.make_file("root.py", "root\n")
        self.make_file("sub/nested.py", "nested\n")
        self.make_file("sub/.hidden", "hidden\n")

        listing = json.loads(pc.pc_list_directory(depth=2))
        self.assertEqual({entry["name"] for entry in listing["entries"]}, {"root.py", "sub", "nested.py", ".hidden"})
        self.assertTrue(json.loads(pc.pc_list_directory(max_entries=1))["truncated"])

    def test_glob_matches_root_and_nested_paths_with_native_segment_rules(self):
        self.make_file("root.PY", "root\n")
        self.make_file("sub/nested.py", "nested\n")
        self.make_file("sub/second/O'Reilly.py", "nested again\n")
        found = json.loads(pc.pc_glob("**/*.py"))
        self.assertNotIn("error", found)
        self.assertEqual({item["relative_path"] for item in found["matches"]},
                         {"root.PY", "sub/nested.py", "sub/second/O'Reilly.py"})
        direct = json.loads(pc.pc_glob("sub/[n]ested.?y"))
        self.assertEqual([item["relative_path"] for item in direct["matches"]], ["sub/nested.py"])
        quoted = json.loads(pc.pc_glob("**/O'Reilly.py"))
        self.assertEqual([item["relative_path"] for item in quoted["matches"]], ["sub/second/O'Reilly.py"])
        self.assertIn("unclosed character class", json.loads(pc.pc_glob("**/bad["))["error"])

    def test_grep_reports_regex_matches_literal_quotes_and_bounds(self):
        payload = "'; Write-Output WRONG; #"
        self.make_file("Apostrophe's folder/root.py", "header\nfoo here\nBAR\n" + payload + "\n")
        self.make_file("Apostrophe's folder/sub/nested.py", "bar there\nfoo|bar as literal\n")
        self.make_file("Apostrophe's folder/sub/binary.bin", "foo\0bar")
        root = "Apostrophe's folder"
        found = json.loads(pc.pc_grep("foo|bar", path=root))
        self.assertNotIn("error", found)
        self.assertEqual({(ntpath.basename(row["path"]), row["line"], row["text"]) for row in found["matches"]},
                         {("root.py", 2, "foo here"), ("nested.py", 1, "bar there"),
                          ("nested.py", 2, "foo|bar as literal")})
        one = json.loads(pc.pc_grep("foo|bar", path=root, max_results=1))
        self.assertEqual(len(one["matches"]), 1)
        self.assertTrue(one["truncated"])
        literal = json.loads(pc.pc_grep(payload, path=root, literal=True))
        self.assertEqual([(row["line"], row["text"]) for row in literal["matches"]], [(4, payload)])
        method, params, timeout = self.calls[-1]
        self.assertEqual((method, timeout), ("execute_command", 22))
        self.assertNotIn(payload, params["command"])
        self.assertEqual(json.loads(base64.b64decode(params["env"]["ORCA_PC_SEARCH_OPTIONS"]))["pattern"], payload)
        self.assertIn("Invalid search pattern", json.loads(pc.pc_grep("["))["error"])
        self.assertIn("one line", json.loads(pc.pc_grep("Hello\nhello"))["error"])

    @unittest.skipUnless(os.name == "nt", "Windows junction fixture")
    def test_search_never_walks_junctions_or_starts_through_one(self):
        powershell = shutil.which("powershell.exe")
        if powershell is None:
            self.skipTest("Windows PowerShell is required")
        self.make_file("search/local.txt", "local\n")
        self.make_file("elsewhere/linked.txt", "linked\n")
        source = "$null = New-Item -ItemType Junction -Path $env:PC_TEST_LINK -Target $env:PC_TEST_TARGET -ErrorAction Stop"
        subprocess.run([powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", source],
                       cwd=self.folder, capture_output=True, check=True, timeout=12,
                       env={**os.environ, "PC_TEST_LINK": str(self.folder / "search" / "junction"),
                            "PC_TEST_TARGET": str(self.folder / "elsewhere")},
                       creationflags=subprocess.CREATE_NO_WINDOW)
        result = json.loads(pc.pc_glob("**/*.txt", path="search"))
        self.assertEqual([row["relative_path"] for row in result["matches"]], ["local.txt"])
        result = json.loads(pc.pc_glob("*.txt", path="search/junction"))
        self.assertIn("reparse point", result["error"])

    def test_text_read_pages_and_cached_hash_enable_checked_edits(self):
        file = Path(self.make_file("docs/sample.txt", "first\nsecond\nthird\n"))

        page = json.loads(pc.pc_read(".\\docs/sample.txt", limit=1))
        self.assertEqual(page["content"], "1: first")
        self.assertEqual(page["next_offset"], 1)
        self.assertTrue(page["truncated"])
        end = json.loads(pc.pc_read(page["path"], offset=page["next_offset"]))
        self.assertEqual(end["content"], "2: second\n3: third")
        self.assertIsNone(end["next_offset"])

        self.make_file("docs/sample.txt", "first\nchanged\nthird\n")
        stale = json.loads(pc.pc_edit("docs/sample.txt", "first", "updated"))
        self.assertIn("SHA-256 conflict", stale["error"])
        self.assertEqual(file.read_text(), "first\nchanged\nthird\n")

        refreshed = json.loads(pc.pc_read(page["path"]))
        self.assertNotEqual(refreshed["sha256"], page["sha256"])
        self.assertEqual(json.loads(pc.pc_edit("docs\\sample.txt", "first", "updated"))["replacements"], 1)
        self.assertEqual(file.read_text(), "updated\nchanged\nthird\n")
        self.assertEqual(self.calls[-1][1]["expected_sha256"], refreshed["sha256"])

    def test_read_continuation_uses_actual_rows_when_byte_budget_clips_page(self):
        self.files.MAX_OUTPUT_CHARS = 12
        self.make_file("long.txt", "short\n" + ("a" * 100) + "\nlast\n")
        first = json.loads(pc.pc_read("long.txt"))
        self.assertTrue(first["truncated"])
        self.assertEqual(first["content"], "1: short\n2: ")
        self.assertEqual(first["next_offset"], 2)
        self.assertEqual(json.loads(pc.pc_read("long.txt", offset=2))["content"], "3: last")

    def test_write_is_create_only_until_read_and_checks_for_overwrite_conflicts(self):
        self.assertIn("sha256", json.loads(pc.pc_write("new.txt", "original")))
        self.assertIsNone(self.calls[-1][1]["expected_sha256"])
        self.assertIn("error", json.loads(pc.pc_write("new.txt", "second")))
        self.assertEqual((self.folder / "new.txt").read_text(), "original")

        page = json.loads(pc.pc_read("new.txt"))
        self.assertIn("sha256", json.loads(pc.pc_write(page["path"], "second")))
        self.assertEqual(self.calls[-1][1]["expected_sha256"], page["sha256"])
        self.assertIn("SHA-256 conflict", json.loads(pc.pc_write("new.txt", "third"))["error"])
        self.assertEqual((self.folder / "new.txt").read_text(), "second")

    def test_cached_digest_is_scoped_and_explicit_digest_is_respected(self):
        self.make_file("same.txt", "alpha")
        digest = json.loads(pc.pc_read("same.txt"))["sha256"]
        alternatives = [("test-session", "test-project", "pc-b", 1),
                        ("other-session", "test-project", "pc-a", 1),
                        ("test-session", "other-project", "pc-a", 1),
                        ("test-session", "test-project", "pc-a", 2)]
        original_row = self.row.copy()
        for session, project, device, epoch in alternatives:
            with self.subTest(session=session, project=project, device=device, epoch=epoch):
                self.row.update(device_id=device, epoch=epoch)
                with patch.dict(os.environ, {"ORCA_LOCAL_CONTEXT": json.dumps({"session": session, "project": project})}):
                    self.assertIn("Read this text file", json.loads(pc.pc_edit("same.txt", "alpha", "beta"))["error"])
                    self.assertIn("error", json.loads(pc.pc_write("same.txt", "beta")))
                    self.assertIsNone(self.calls[-1][1]["expected_sha256"])
        self.row.update(original_row)
        self.assertIn("SHA-256 conflict", json.loads(pc.pc_edit("same.txt", "alpha", "beta", "0" * 64))["error"])
        self.assertEqual(json.loads(pc.pc_edit("same.txt", "alpha", "beta", digest))["replacements"], 1)

    def test_image_read_returns_binary_content_without_caching_a_digest(self):
        self.responses["read_image"] = {"base64": base64.b64encode(_IMAGE).decode(), "mimetype": "image/png",
                                        "path": str(self.folder / "example.PNG"), "sha256": "0" * 64}
        metadata, image = pc.pc_read("example.PNG", max_size=480)
        self.assertEqual(self.calls[-1], ("read_image", {"path": "example.PNG", "max_size": 480}, 60))
        self.assertNotIn("base64", json.loads(metadata))
        self.assertEqual(image.to_image_content().mimeType, "image/png")
        self.assertEqual(image.data, _IMAGE)
        self.assertIn("Read this text file", json.loads(pc.pc_edit("example.PNG", "a", "b"))["error"])
        self.make_file("example.PNG", "text with an image extension")
        self.assertIn("text with an image extension", json.loads(pc.pc_read("example.PNG", kind="text"))["content"])

    def test_shell_run_preserves_feedback_and_uses_project_default(self):
        self.responses["execute_command"] = {"task_id": "worker-task", "stdout": "actual stdout", "stderr": "actual stderr",
                                             "exit_code": 7, "execution_state": "completed", "truncated": False}
        result = json.loads(pc.pc_shell(command="Write-Output hi", timeout=3, env={"FOO": "bar"}))
        self.assertEqual((result["stdout"], result["stderr"], result["exit_code"]), ("actual stdout", "actual stderr", 7))
        self.assertTrue(result["task_id"].startswith("pc-task-"))
        self.assertEqual(self.calls[-1], ("execute_command", {"command": "Write-Output hi", "timeout": 3,
                         "max_output_chars": 200000, "env": {"FOO": "bar"}}, 13))
        self.assertEqual(json.loads(pc.pc_shell(command="hi", timeout=61))["execution_state"], "not_started")
        before = len(self.calls)
        self.assertIn("Unexpected parameters", json.loads(pc.pc_shell(command="hi", task_id="worker-task"))["error"])
        self.assertEqual(len(self.calls), before)
        self.responses["execute_command"] = pc.bridge.BridgeError("connection lost", unknown=True)
        self.assertEqual(json.loads(pc.pc_shell(command="hi"))["execution_state"], "unknown")

    def test_shell_tasks_preserve_owned_references_and_byte_offsets(self):
        self.responses.update(start_process={"task_id": "raw-id", "status": "running"},
                              start_task={"task_id": "batch-id", "status": "running"},
                              read_output={"task_id": "raw-id", "output": "log", "next_offset": 35, "truncated": True},
                              read_log={"task_id": "raw-id", "stdout": "last line\n", "truncated": True},
                              check_status={"task_id": "raw-id", "status": "running"},
                              write_stdin={"task_id": "raw-id", "input_closed": True, "bytes_written": 3},
                              stop_task={"task_id": "raw-id", "terminated": True, "status": "cancelled"})
        start = json.loads(pc.pc_shell(action="start", program="D:/tools/runner.exe", args=["literal arg"]))
        self.assertEqual(self.calls[-1][0:2], ("start_process", {"program": "D:\\tools\\runner.exe", "args": ["literal arg"]}))
        reference = start["task_id"]
        self.assertNotEqual(reference, "raw-id")
        page = json.loads(pc.pc_shell(action="read", task_id=reference, offset=32, max_bytes=3))
        self.assertEqual((page["task_id"], page["output"], page["next_offset"]), (reference, "log", 35))
        self.assertEqual(self.calls[-1][1], {"task_id": "raw-id", "offset": 32, "max_bytes": 3})
        tail = json.loads(pc.pc_shell(action="read", task_id=reference, tail_lines=1))
        self.assertEqual((tail["task_id"], tail["stdout"]), (reference, "last line\n"))
        self.assertEqual(self.calls[-1][:2], ("read_log", {"task_id": "raw-id", "lines": 1}))
        self.assertIn("without offset or max_bytes", json.loads(pc.pc_shell(action="read", task_id=reference,
                                                                            tail_lines=1, offset=0))["error"])
        self.assertEqual(json.loads(pc.pc_shell(action="status", task_id=reference, details=True))["status"], "running")
        self.assertEqual(self.calls[-1][1], {"task_id": "raw-id", "details": True})
        self.assertTrue(json.loads(pc.pc_shell(action="input", task_id=reference, text="hi\n", close=True))["input_closed"])
        self.assertTrue(json.loads(pc.pc_shell(action="stop", task_id=reference))["terminated"])

        before = len(self.calls)
        self.assertIn("another device or session", json.loads(pc.pc_shell(action="read", task_id="raw-id"))["error"])
        self.row["device_id"] = "pc-b"
        self.assertIn("another device or session", json.loads(pc.pc_shell(action="stop", task_id=reference))["error"])
        self.assertEqual(len(self.calls), before)
        self.row["device_id"] = "pc-a"
        self.state = {"tasks": {}}
        with self.routing_context():
            self.assertIn("another device or session", json.loads(pc.pc_shell(action="stop", task_id=reference))["error"])
        pc.pc_shell(action="start", program="D:\\tools\\runner.exe", interactive=False)
        self.assertEqual(self.calls[-1][0], "start_task")

    def test_desktop_preserves_local_gate_snapshot_and_release(self):
        operation = {"tool": "get_app_state", "app": "Example"}
        self.responses["desktop"] = pc.bridge.BridgeError("Desktop control is disabled in the local panel")
        self.assertIn("disabled in the local panel", json.loads(pc.pc_desktop(operation))["error"])
        self.responses["desktop"] = {"ok": True, "snapshot": {"snapshotId": "one", "screenshotMimeType": "image/png",
                                                              "screenshotBase64": base64.b64encode(_IMAGE).decode()}}
        metadata, image = pc.pc_desktop(operation)
        self.assertEqual(json.loads(metadata)["snapshot"]["snapshotId"], "one")
        self.assertNotIn("screenshotBase64", metadata)
        self.assertEqual(image.data, _IMAGE)
        self.assertEqual(self.calls[-1], ("desktop", {"operation": operation}, 50))
        self.responses["desktop_release"] = {"released": True}
        self.assertTrue(json.loads(pc.pc_desktop({"tool": "release"}))["released"])
        self.assertEqual(self.calls[-1][0:2], ("desktop_release", {}))


if __name__ == "__main__":
    unittest.main()
