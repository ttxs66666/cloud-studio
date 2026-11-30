"""Two isolated loopback workers: no actual PC, relay, GUI or VPN is accessed."""
import asyncio
import concurrent.futures
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import local_mcp  # initialize the conversation
import pc_compat
import device_routing as routing
import vps_mcp as bridge


class FakeWorker(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = self.rfile.read(int(self.headers.get('Content-Length', '0')))
        server = self.server
        epoch = self.headers.get('X-Orca-PC-Epoch')
        authorization = self.headers.get('Authorization')
        if epoch != str(server.epoch) or authorization != 'Bearer ' + server.token:
            return self.reply({'error': 'epoch/token refused'}, 409)
        server.calls.append((self.path, epoch, payload))
        server.last_control_proof = self.headers.get('X-Orca-Control')
        if self.path == '/stream/read':
            return self.reply(server.received if server.received is not None else server.marker.encode(), binary=True)
        if self.path == '/stream/write':
            if server.block_stream:
                server.entered.set()
                if not server.release.wait(5):
                    return self.reply({'error': 'test stream deadline'}, 500)
            server.received = payload
            return self.reply({'bytes': len(payload), 'offset': len(payload)})
        data = json.loads(payload)
        method, params = data['method'], data['params']
        if method == server.block_rpc_method:
            server.entered.set()
            if not server.release.wait(5):
                return self.reply({'error': 'test RPC deadline'}, 500)
        if method == server.drop_rpc_method:
            # Accepted request with no response: its side effects are uncertain.
            self.close_connection = True
            return
        result = {'marker': server.marker, 'method': method, 'params': params}
        if method == 'control_status':
            result.update(authorized=False, auth_mode='hybrid', local_access_enabled=True,
                          authorization_source=None, control_paused=False)
        if method in ('start_task', 'start_process', 'execute_command'):
            result['task_id'] = 'same-worker-task-id'
        if method == 'get_context':
            result.update(platform='windows', shell='powershell')
        if method == 'fs_open_write':
            result.update(transfer_id='fake-transfer', stream_protocol=1)
        if method == 'fs_commit':
            data = server.received if server.received is not None else b''
            result.update(publication_state='published', size=len(data),
                          sha256=hashlib.sha256(data).hexdigest())
        if method == 'fs_stat':
            data = server.received if server.received is not None else server.marker.encode()
            result.update(exists=True, type='file', size=len(data), mtime_ns=1,
                          file_identity='fake-file', stream_protocol=1,
                          sha256=hashlib.sha256(data).hexdigest())
        self.reply(result)

    def reply(self, value, status=200, binary=False):
        data = value if binary else json.dumps(value).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/octet-stream' if binary else 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def start_worker(marker):
    class ExclusiveHTTPServer(http.server.ThreadingHTTPServer):
        allow_reuse_address = False
    for port in range(47800, 47900):
        try:
            server = ExclusiveHTTPServer(('127.0.0.1', port), FakeWorker)
            break
        except OSError:
            continue
    else:
        raise RuntimeError('No isolated test port available')
    server.marker, server.token, server.epoch = marker, 'fake-' + marker, 1
    server.calls, server.block_stream, server.received = [], False, None
    server.entered, server.release = threading.Event(), threading.Event()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def invoke(name, arguments=None):
    result = asyncio.run(pc_compat.mcp.call_tool(name, arguments or {}))
    blocks = result[0] if isinstance(result, tuple) else result
    values = [item.text for item in blocks if getattr(item, 'type', None) == 'text']
    return json.loads(values[0]) if values else None


class RoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.a, cls.b = start_worker('PC_A'), start_worker('PC_B')

    @classmethod
    def tearDownClass(cls):
        for worker in (cls.a, cls.b):
            worker.shutdown(); worker.server_close()

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.registry_path = self.root / 'registry.json'
        self.saved_env = {key: os.environ.get(key) for key in
                          ('ORCA_PC_REGISTRY', 'ORCA_PC_SELECTIONS', 'ORCA_LOCAL_CONTEXT')}
        self.addCleanup(self.restore_env)
        os.environ['ORCA_PC_REGISTRY'] = str(self.registry_path)
        os.environ['ORCA_PC_SELECTIONS'] = str(self.root / 'selections')
        os.environ['ORCA_LOCAL_CONTEXT'] = json.dumps({'session': 'test-session', 'agent': 'test'})
        self.rows = []
        for device, worker in [('pc-a', self.a), ('pc-b', self.b)]:
            worker.calls.clear(); worker.epoch = 1; worker.received = None
            worker.block_stream = False; worker.entered.clear(); worker.release.clear()
            worker.block_rpc_method = worker.drop_rpc_method = None
            token = self.root / (device + '.token'); token.write_text(worker.token)
            self.rows.append({'device_id': device, 'display_name': worker.marker,
                              'port': worker.server_port, 'token_file': str(token),
                              'online': True, 'epoch': 1})
        self.write_registry()

    def restore_env(self):
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def write_registry(self):
        temporary = self.root / 'registry.new'
        temporary.write_text(json.dumps({'version': 1, 'devices': self.rows}))
        os.replace(temporary, self.registry_path)

    def test_selection_required_even_with_one_online(self):
        self.rows[1]['online'] = False; self.write_registry()
        self.assertTrue(invoke('list_devices')['selection_required'])
        with self.assertRaises(Exception):
            invoke('get_context')
        self.assertFalse(self.a.calls)

    def test_control_proof_is_stable_in_process_distinct_per_device_and_rotates_after_end(self):
        invoke('select_device', {'device_id':'pc-a'})
        result = invoke('pair_control', {'code':'123456'})
        first = self.a.last_control_proof
        self.assertGreaterEqual(len(first), 32)
        self.assertNotIn(first, json.dumps(result))
        invoke('control_status'); self.assertEqual(first, self.a.last_control_proof)
        invoke('select_device', {'device_id':'pc-b'}); invoke('control_status')
        self.assertNotEqual(first, self.b.last_control_proof)
        os.environ['ORCA_LOCAL_CONTEXT'] = json.dumps({'session': 'another-session'})
        invoke('select_device', {'device_id':'pc-a'}); invoke('control_status')
        self.assertNotEqual(first, self.a.last_control_proof)
        os.environ['ORCA_LOCAL_CONTEXT'] = json.dumps({'session': 'test-session'})
        invoke('select_device', {'device_id':'pc-a'}); invoke('control_status')
        self.assertEqual(first, self.a.last_control_proof)
        invoke('select_device', {'device_id':'pc-a'}); invoke('end_pairing'); invoke('control_status')
        self.assertNotEqual(first, self.a.last_control_proof)

    def test_proof_is_memory_only_and_not_shared_with_new_mcp_process(self):
        invoke('select_device', {'device_id': 'pc-a'}); invoke('control_status')
        first = self.a.last_control_proof
        for file in (self.root / 'selections').glob('*.json'):
            self.assertNotIn(first, file.read_text())
        code = ("import os;os.environ['ORCA_LOCAL_SESSION']='test-session';"
                "import local_mcp,device_routing as r,control_auth as a;"
                "\nwith r.operation():\n print(a.proof())")
        child = subprocess.run([sys.executable, '-c', code], cwd=ROOT,
                               env=os.environ.copy(), text=True, capture_output=True,
                               check=True, timeout=15)
        self.assertNotEqual(first, child.stdout.strip())

    def test_control_status_is_a_single_inspection_rpc(self):
        invoke('select_device', {'device_id': 'pc-a'})
        result = invoke('control_status')
        self.assertEqual(result['auth_mode'], 'hybrid')
        self.assertTrue(result['local_access_enabled'])
        self.assertFalse(result['authorized'])
        self.assertIsNone(result['authorization_source'])
        self.assertFalse(result['control_paused'])
        self.assertEqual([json.loads(body)['method'] for _, _, body in self.a.calls], ['control_status'])

    def test_two_devices_context_and_no_offline_fallback(self):
        invoke('select_device', {'device_id': 'pc-a'})
        first = invoke('get_context')
        self.assertEqual(first['marker'], 'PC_A')
        self.assertEqual(first['selected_device'], {'device_id': 'pc-a', 'display_name': 'PC_A', 'epoch': 1})
        invoke('select_device', {'device_id': 'pc-b'})
        self.assertEqual(invoke('get_context')['marker'], 'PC_B')
        self.rows[1]['online'] = False; self.write_registry()
        before = len(self.a.calls), len(self.b.calls)
        with self.assertRaises(Exception):
            invoke('get_context')
        self.assertEqual(before, (len(self.a.calls), len(self.b.calls)))

    def test_task_ids_bound_to_session_device_and_stable_across_reconnect(self):
        invoke('select_device', {'device_id': 'pc-a'})
        a = invoke('start_task', {'program': r'C:\fake.exe'})['task_id']
        proof = self.a.last_control_proof
        # Accept persisted task refs from the previous cloud version as well.
        with routing._locked_session() as state:
            state['tasks'][a]['epoch'] = 1
        invoke('select_device', {'device_id': 'pc-b'})
        b = invoke('start_process', {'program': r'C:\fake.exe'})['task_id']
        self.assertNotEqual(a, b)
        before = len(self.b.calls)
        self.assertIn('error', invoke('stop_task', {'task_id': a}))
        self.assertEqual(before, len(self.b.calls))
        self.assertEqual(invoke('read_output', {'task_id': b})['params']['task_id'], b)
        self.assertEqual(json.loads(self.b.calls[-1][2])['params']['task_id'], 'same-worker-task-id')
        invoke('select_device', {'device_id': 'pc-a'})
        self.assertEqual(invoke('stop_task', {'task_id': a})['marker'], 'PC_A')
        self.rows[0]['epoch'] = 2; self.a.epoch = 2; self.write_registry()
        self.assertEqual(invoke('get_context')['selected_device']['epoch'], 2)
        self.assertEqual(self.a.last_control_proof, proof)
        checked = invoke('check_status', {'task_id': a})
        self.assertEqual(checked['params']['task_id'], a)
        self.assertEqual(json.loads(self.a.calls[-1][2])['params']['task_id'], 'same-worker-task-id')
        self.assertEqual(invoke('start_task', {'program': r'C:\fake.exe'})['task_id'], a)
        os.environ['ORCA_LOCAL_CONTEXT'] = json.dumps({'session': 'another-session'})
        invoke('select_device', {'device_id': 'pc-b'})
        self.assertIn('error', invoke('write_stdin', {'task_id': b, 'text': 'x'}))

    def test_changed_endpoint_requires_explicit_reselection(self):
        invoke('select_device', {'device_id': 'pc-a'})
        for key, replacement in [('port', 47999), ('token_file', str(self.root / 'replacement.token'))]:
            original = self.rows[0][key]
            self.rows[0][key] = replacement
            self.rows[0]['epoch'] += 1
            self.write_registry()
            with self.assertRaises(routing.RoutingError):
                with routing.operation():
                    self.fail('Changed endpoint must never be adopted automatically')
            self.rows[0][key] = original
        self.assertFalse(self.a.calls)
        self.assertFalse(self.b.calls)

    def test_rpc_and_both_stream_paths_carry_epoch(self):
        invoke('select_device', {'device_id': 'pc-a'})
        with routing.operation():
            bridge._rpc('get_context', {})
            source = io.BytesIO(b'upload-marker')
            bridge._binary_transfer('upload', 'transfer-A', source, 13)
            sink = io.BytesIO()
            bridge._binary_transfer('download', r'C:\fake', 13, sink)
        self.assertEqual(sink.getvalue(), b'upload-marker')
        self.assertEqual([path for path, _, _ in self.a.calls], ['/rpc', '/stream/write', '/stream/read'])
        self.assertTrue(all(epoch == '1' for _, epoch, _ in self.a.calls))

    def test_selection_locked_across_compound_transfer(self):
        invoke('select_device', {'device_id': 'pc-a'})
        self.a.block_stream = True
        source = self.root / 'upload.bin'
        source.write_bytes(b'PC_A_FILE' * 150000)
        def transfer():
            with routing.operation():
                return bridge._upload_file(source, r'C:\fake\upload.bin', True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            active = pool.submit(transfer)
            self.assertTrue(self.a.entered.wait(3))
            selection = pool.submit(routing.select_device, 'pc-b')
            time.sleep(0.15)
            self.assertFalse(selection.done())
            self.a.release.set()
            self.assertEqual(active.result(3)['status'], 'success')
            self.assertEqual(selection.result(3)['selected_device']['device_id'], 'pc-b')
        self.assertEqual([path for path, _, _ in self.a.calls], ['/rpc', '/rpc', '/stream/write', '/rpc'])
        self.assertFalse(self.b.calls)
        self.assertEqual(invoke('get_context')['marker'], 'PC_B')

    def test_verified_file_roundtrip_uses_selected_device(self):
        invoke('select_device', {'device_id': 'pc-b'})
        source, target = self.root / 'source.bin', self.root / 'download.bin'
        source.write_bytes(b'PC_B_FILE' * 150000)
        with routing.operation():
            uploaded = bridge._upload_file(source, r'C:\fake\large.bin', True)
            downloaded = bridge._download_file(r'C:\fake\large.bin', target, True)
        self.assertEqual(uploaded['status'], 'success')
        self.assertEqual(downloaded['status'], 'success')
        self.assertEqual(target.read_bytes(), source.read_bytes())
        self.assertEqual(uploaded['sha256'], downloaded['sha256'])
        self.assertFalse(self.a.calls)
        self.assertTrue(all(epoch == '1' for _, epoch, _ in self.b.calls))

    def test_epoch_change_mid_operation_refuses_next_rpc(self):
        invoke('select_device', {'device_id': 'pc-a'})
        with routing.operation():
            bridge._rpc('fs_open_write', {})
            self.rows[0]['epoch'] = 2; self.write_registry(); self.a.epoch = 2
            with self.assertRaises(bridge.BridgeError):
                bridge._rpc('fs_commit', {})
            with self.assertRaises(bridge.BridgeError):
                bridge._binary_transfer('upload', 'old-transfer', io.BytesIO(b'x'), 1)
        self.assertEqual(len(self.a.calls), 1)

    def test_stale_inflight_mutation_response_is_unknown_and_never_replayed(self):
        invoke('select_device', {'device_id': 'pc-a'})
        self.a.block_rpc_method = 'start_task'
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(invoke, 'start_task', {'program': r'C:\fake.exe'})
            try:
                self.assertTrue(self.a.entered.wait(3))
                self.rows[0]['epoch'] = 2; self.a.epoch = 2; self.write_registry()
            finally:
                self.a.release.set()
            result = pending.result(5)
        self.assertEqual(result['request_state'], 'unknown')
        self.assertNotIn('task_id', result)
        with routing._locked_session() as state:
            self.assertEqual(state['tasks'], {})
        self.assertEqual(len(self.a.calls), 1)
        self.assertFalse(self.b.calls)
        self.assertEqual(invoke('get_context')['selected_device']['epoch'], 2)
        self.assertEqual([json.loads(body)['method'] for _, _, body in self.a.calls], ['start_task', 'get_context'])

    def test_lost_mutation_response_is_not_retried(self):
        invoke('select_device', {'device_id': 'pc-a'})
        self.a.drop_rpc_method = 'write_file'
        result = invoke('write_file', {'path': r'C:\fake.txt', 'content': 'one mutation'})
        self.assertEqual(result['request_state'], 'unknown')
        self.assertEqual([json.loads(body)['method'] for _, _, body in self.a.calls], ['write_file'])
        self.assertFalse(self.b.calls)

    def test_selection_lock_spans_cli_processes(self):
        invoke('select_device', {'device_id': 'pc-a'})
        code = ("import os,sys;os.environ['ORCA_LOCAL_SESSION']='test-session';"
                "import local_mcp,device_routing as r,vps_mcp as b;"
                "\nwith r.operation():\n b._rpc('fs_open_write',{});"
                "print('LOCKED',flush=True);sys.stdin.readline();b._rpc('fs_commit',{})")
        child = subprocess.Popen([sys.executable, '-u', '-c', code], cwd=ROOT,
                                 env=os.environ.copy(), text=True, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        selection = None
        try:
            self.assertEqual(child.stdout.readline().strip(), 'LOCKED')
            selection = subprocess.Popen([sys.executable, str(ROOT / 'cloud_cli.py'),
                                          '--session', 'test-session', 'select_device',
                                          '{"device_id":"pc-b"}'], env=os.environ.copy(),
                                         text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            time.sleep(1.5)  # Allow the second interpreter to load MCP and contend.
            self.assertIsNone(selection.poll())
            child.communicate('\n', timeout=5)
            self.assertEqual(child.returncode, 0)
            output, errors = selection.communicate(timeout=8)
            self.assertEqual(selection.returncode, 0, errors)
            self.assertIn('pc-b', output)
            self.assertEqual([json.loads(body)['method'] for path, _, body in self.a.calls],
                             ['fs_open_write', 'fs_commit'])
            self.assertFalse(self.b.calls)
        finally:
            for process in (child, selection):
                if process is not None and process.poll() is None:
                    process.kill(); process.communicate()

    def test_cli_persistent_selection_and_no_implicit_session(self):
        env = os.environ.copy()
        def cli(*args):
            return subprocess.run([sys.executable, str(ROOT / 'cloud_cli.py'), *args], env=env,
                                  text=True, capture_output=True, timeout=15)
        self.assertNotEqual(cli('get_context').returncode, 0)
        self.assertEqual(cli('--session', 'cli-one', 'select_device', '{"device_id":"pc-b"}').returncode, 0)
        context = cli('--session', 'cli-one', 'get_context')
        self.assertEqual(context.returncode, 0, context.stderr)
        self.assertIn('PC_B', context.stdout)
        other = cli('--session', 'cli-two', 'get_context')
        self.assertNotEqual(other.returncode, 0)

    def test_schema_compatibility_with_old_22(self):
        legacy_dir = os.environ.get('CLOUD_STUDIO_LEGACY_MCP_DIR')
        expected = json.loads((ROOT / 'baseline-schemas.json').read_text(encoding='utf-8'))
        if legacy_dir and Path(legacy_dir).exists():
            old = Path(legacy_dir)
            code = ('import sys,json,asyncio;sys.path.insert(0,sys.argv[1]);import local_mcp;'
                    'print(json.dumps({t.name:t.inputSchema for t in asyncio.run(local_mcp.mcp.list_tools())}))')
            baseline = subprocess.run([sys.executable, '-c', code, str(old)], capture_output=True,
                                      text=True, check=True, timeout=15)
            self.assertEqual(expected, json.loads(baseline.stdout))
        actual = {tool.name: tool.inputSchema for tool in asyncio.run(pc_compat.mcp.list_tools())}
        self.assertEqual(len(expected), 22)
        self.assertEqual(len(actual), 27)
        self.assertEqual(expected, {key: actual[key] for key in expected})

    def test_all_local_tools_are_discoverable_with_deferred_loading(self):
        catalog = asyncio.run(local_mcp.mcp.list_tools())
        self.assertEqual(len(catalog), 13)
        for tool in catalog:
            with self.subTest(tool=tool.name):
                wire = tool.model_dump(by_alias=True, exclude_none=True)
                self.assertIs(wire['_meta']['anthropic/alwaysLoad'], False)


if __name__ == '__main__':
    unittest.main(verbosity=2)
