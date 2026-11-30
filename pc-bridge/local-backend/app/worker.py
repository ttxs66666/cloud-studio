"""Orca Local: authenticated local executor; cloud and UI share one owner process."""
from __future__ import annotations
import atexit, hashlib, hmac, json, os, re, signal, socket, subprocess, threading, time, uuid
from contextlib import contextmanager
from pathlib import Path
import base_worker as base
from file_tools import FileTools
from desktop_runtime import DesktopRuntime
from task_runtime import spawn
from control_gate import ControlGate


class Worker(base.Worker):
    def __init__(self, config):
        super().__init__(config)
        self.context = threading.local()
        self.activity_lock = threading.RLock()
        self.active, self.recent, self.project_tools = {}, [], {}
        self.desktop_enabled = bool(config.get('desktop_enabled', False))
        self.desktop = DesktopRuntime(Path(__file__).parent/'vendor'/'orca-runtime.ps1', Path(self.state_dir)/'desktop')
        if config.get('desktop_arbiter') is not None:
            from desktop_arbiter import ChannelDesktop
            self.desktop = ChannelDesktop(self.desktop, config['desktop_arbiter'], config['channel_id'])
        self.desktop.set_enabled(self.desktop_enabled)
        self.interactive = {}
        self.input_busy = set()
        self.control = ControlGate(base.BridgeError, config.get('totp_store'), config.get('auth_mode', 'totp'))
        self.operation_lock = threading.RLock()
        self.reset_lock = threading.RLock()
        self.control_streams = set()

    def begin_request(self, client, proof, connection_id):
        self.context.client = self.client_context(client)
        self.context.identity = self.control.identity(client.get('session') if isinstance(client, dict) else None, proof)
        self.context.connection_id = connection_id
        with self.lock:
            self.context.generation = self.control.generation
        self.context.local_admin = False

    def _assert_request_active(self, *, claim=True):
        with self.lock:
            if self.closed:
                raise base.BridgeError('Local worker is closing', 503)
            owner = self.control.require(getattr(self.context, 'identity', None),
                    getattr(self.context, 'connection_id', None), getattr(self.context, 'generation', -1),
                    claim=claim, agent=getattr(self.context, 'client', {}).get('agent', 'Cloud agent'))
            self.context.owner = owner
            return owner

    @contextmanager
    def control_operation(self):
        # A queued operation must revalidate after taking the serialization lock.
        with self.operation_lock:
            self._assert_request_active()
            yield
            self._assert_request_active()

    @contextmanager
    def mutation_commit(self):
        # The transport fence and each short OS commit share this lock. Preparing
        # data and waiting for a process must never hold the commit lock.
        with self.lock:
            if not getattr(self.context, 'local_admin', False):
                self._assert_request_active()
            yield

    def local_control_status(self):
        with self.lock:
            return self.control.status()

    def transport_changed(self, connection_id=None):
        """Fence in-flight calls, retain controller ownership and background jobs."""
        with self.reset_lock:
            with self.lock:
                if self.control.connection_id == connection_id:
                    return
                self.control.transport(connection_id)
                sockets = list(self.control_streams)
            for connection in sockets:
                try: connection.shutdown(socket.SHUT_RDWR)
                except OSError: pass
            # Release stuck keys and old screenshot references; local opt-in remains.
            self.desktop.revoke()

    def set_auth_mode(self, mode):
        if mode not in ControlGate.MODES:
            raise ValueError('请选择有效的身份验证方式。')
        with self.reset_lock:
            if self.control.mode == mode:
                return self.local_control_status()
            self.reset_control(keep_connection=True)
            with self.lock:
                self.control.mode = mode
                self.control.paused = False
            return self.local_control_status()

    def set_local_access(self, enabled):
        if type(enabled) is not bool:
            raise ValueError('本机快捷授权开关参数不正确。')
        with self.reset_lock:
            with self.lock:
                if self.control.mode == 'totp':
                    raise ValueError('请先选择“验证器加本机快捷授权”。')
            if not enabled:
                self.reset_control(keep_connection=True)
            with self.lock:
                self.control.set_local_access(enabled)
            return self.local_control_status()

    def reset_control(self, connection_id=None, *, keep_connection=False, caller=False):
        with self.reset_lock:
            with self.lock:
                if caller:
                    self._assert_request_active()
                if keep_connection:
                    connection_id = self.control.connection_id
                # Fence first, before waiting for any running operation or pipe.
                self.control.reset(None)
                sockets = list(self.control_streams)
            for connection in sockets:
                try: connection.shutdown(socket.SHUT_RDWR)
                except OSError: pass
            self.desktop.revoke()
            cleanup_failed = False
            with self.lock:
                for task in list(self.tasks.values()):
                    try:
                        self._cancel_task(task)
                        cleanup_failed |= bool(task.get('cancel_unverified'))
                    except (OSError, subprocess.TimeoutExpired): cleanup_failed = True
                    finally: task['job'].close()
            # Running synchronous OS file calls may already have committed effects.
            # Drain them before returning; no queued old request can begin an action.
            with self.operation_lock:
                pass
            # Do not hold operation_lock while acquiring a transfer lock: streams
            # hold their transfer lock while taking per-block operation locks.
            previous = getattr(self.context, 'local_admin', False)
            self.context.local_admin = True
            try:
                for transfer_id in list(self.transfers):
                    try: super().fs_abort(transfer_id)
                    except (base.BridgeError, OSError):
                        # Preserve an unprovable path, but never retain an open handle
                        # or let a later controller adopt this transfer identifier.
                        transfer = self.transfers.pop(transfer_id, None)
                        if transfer:
                            try: transfer['stream'].close()
                            except OSError: pass
            finally:
                self.context.local_admin = previous
            with self.lock:
                self.control.connection_id = None if cleanup_failed else connection_id
            if cleanup_failed:
                raise base.BridgeError('Control revoked; task termination could not be verified',503)
            return self.local_control_status()

    @contextmanager
    def stream_request(self, connection):
        with self.lock:
            self._assert_request_active()
            self.control_streams.add(connection)
        try:
            yield
        finally:
            with self.lock: self.control_streams.discard(connection)

    def client_context(self, context):
        context = context if isinstance(context, dict) else {}
        def safe(key, default):
            value = str(context.get(key, default))[:100]
            return re.sub(r'[^\w .:-]', '_', value)
        project = re.sub(r'[^a-zA-Z0-9_-]', '_', str(context.get('project', 'default')))[:80] or 'default'
        return {'session': safe('session', 'unknown'), 'agent': safe('agent', 'Cloud agent'), 'project': project}

    def publish(self):
        with self.activity_lock:
            payload = {'activities': list(self.active.values()), 'recent': self.recent[-80:],
                       'desktop_enabled': self.desktop_enabled, 'updated_at': time.time()}
            dest = Path(self.state_dir)/'activities.json'
            tmp = dest.with_suffix('.tmp')
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            os.replace(tmp, dest)

    def _register_task(self, *args, **kwargs):
        task = super()._register_task(*args, **kwargs)
        task['client'] = getattr(self.context, 'client', {})
        task['controller'] = getattr(self.context, 'owner', None)
        return task

    def _task(self, task_id):
        task = super()._task(task_id)
        if not getattr(self.context, 'local_admin', False) and task.get('controller') != self._assert_request_active():
            raise base.BridgeError('Unknown task_id', 404)
        return task

    def _transfer(self, transfer_id):
        transfer = super()._transfer(transfer_id)
        if not getattr(self.context, 'local_admin', False) and transfer.get('controller') != self._assert_request_active():
            raise base.BridgeError('Unknown transfer_id', 404)
        return transfer

    def fs_open_write(self, *args, **kwargs):
        with self.mutation_commit():
            result = super().fs_open_write(*args, **kwargs)
            self.transfers[result['transfer_id']]['controller'] = self.context.owner
            return result

    def kill_process(self, pid=None, task_id=None):
        with self.mutation_commit():
            if task_id is not None:
                self._task(task_id)
            if pid is not None:
                for task in self.tasks.values():
                    if task['pid'] == pid and task.get('controller') != self._assert_request_active():
                        raise base.BridgeError('Task belongs to an earlier controller', 403)
            return super().kill_process(pid=pid, task_id=task_id)

    def check_status(self, task_id=None, details=False):
        result = super().check_status(task_id, details)
        if task_id is None:
            with self.lock:
                owner = self._assert_request_active()
                result['tasks'] = [item for item in result['tasks'] if self.tasks.get(item['task_id'], {}).get('controller') == owner]
        return result

    def _task_summary(self, task, *args, **kwargs):
        result = super()._task_summary(task, *args, **kwargs)
        result.update(task.get('client', {}))
        return result

    def rpc(self, method, params):
        if not isinstance(params, dict):
            raise base.BridgeError('params must be an object')
        # Never publish OTP-bearing calls in activities, recent, or logs.
        if method == 'control_status':
            with self.lock:
                try: self._assert_request_active(claim=False); authorized = True
                except base.BridgeError: authorized = False
                return {**self.control.status(), 'authorized': authorized}
        if method == 'pair_control':
            if set(params) != {'code'}:
                raise base.BridgeError('Expected code')
            with self.lock:
                if self.closed: raise base.BridgeError('Local worker is closing',503)
                return self.control.pair(params['code'], getattr(self.context, 'identity', None),
                    getattr(self.context, 'connection_id', None), getattr(self.context, 'generation', -1),
                    getattr(self.context, 'client', {}).get('agent', 'Cloud agent'))
        if method == 'end_pairing':
            if params: raise base.BridgeError('No parameters expected')
            self.reset_control(keep_connection=True, caller=True)
            return {'authorized': False, 'control_state': self.control.state}
        if method == 'execute_command':
            # Spawning is fenced under self.lock in the base worker. The command
            # wait must leave status, stop and reconnected requests available.
            self._assert_request_active()
            result = self._rpc(method, params)
            self._assert_request_active()
            return result
        with self.control_operation():
            return self._rpc(method, params)

    def _rpc(self, method, params):
        if not isinstance(params, dict):
            raise base.BridgeError('params must be an object')
        client = getattr(self.context, 'client', self.client_context({}))
        folder = Path(self.workspace)/client['project']
        with self.mutation_commit():
            folder.mkdir(parents=True, exist_ok=True)
            self.project_tools.setdefault(client['project'], FileTools(str(folder), commit_guard=self.mutation_commit))
        params = dict(params)
        if method in ('execute_command', 'start_task', 'start_process') and params.get('working_dir') is None:
            params['working_dir']=str(folder)
        if method in ('execute_command','start_task','start_process'):
            scratch=Path(self.state_dir)/'tmp'/client['project']
            with self.mutation_commit():scratch.mkdir(parents=True,exist_ok=True)
            child_env={'TEMP':str(scratch),'TMP':str(scratch)}
            child_env.update(params.get('env') or {})
            params['env']=child_env
        if method == 'list_dir':
            if params.get('dir_path') is None:params['dir_path']=str(folder)
        rid = uuid.uuid4().hex
        item = {**client, 'id': rid, 'method': method, 'path': str(params.get('path', params.get('working_dir', params.get('dir_path', folder))))[:300],
                'started_at': time.time(), 'status': 'running'}
        with self.activity_lock:
            self.active[rid] = item
            self.publish()
        status = 'done'
        try:
            files = self.project_tools[client['project']]
            if method in ('read_file','write_file','edit_file','search_files','list_directory','make_directory','move_file','read_image'):
                return getattr(files, method)(**params)
            if method == 'get_context':
                with self.mutation_commit():
                    (folder/'downloads').mkdir(exist_ok=True);(folder/'outputs').mkdir(exist_ok=True)
                return {**client, 'platform':'windows', 'workspace':str(folder), 'workspace_root':self.workspace,
                        'desktop_enabled':self.desktop_enabled, 'home':str(Path.home()), 'shell':'powershell',
                        'downloads':str(folder/'downloads'), 'outputs':str(folder/'outputs'),
                        'permission_boundary':'Runs as the Windows user, not a filesystem sandbox.'}
            if method == 'desktop':
                if not self.desktop_enabled:
                    raise base.BridgeError('Desktop control is disabled in the local panel', 403)
                return self.desktop.call(params['operation'], session_id=self.context.owner,
                                         authorization=self._assert_request_active)
            if method == 'desktop_release':
                self.desktop.release(self.context.owner)
                return {'released':True}
            if method == 'start_process':
                return self.start_process(**params)
            if method == 'write_stdin':
                return self.write_stdin(**params)
            if method == 'read_output':
                return self.read_output(**params)
            return super().rpc(method, params)
        except Exception:
            status = 'error'
            raise
        finally:
            with self.activity_lock:
                self.active.pop(rid, None)
                self.recent.append({**item, 'status':status, 'at':time.time()})
                self.recent = self.recent[-80:]
                self.publish()

    def start_process(self, program, args=None, working_dir=None, env=None):
        program = base.checked_path(program, existing=True)
        working_dir = base.checked_path(working_dir or self.workspace, existing=True)
        if not isinstance(args or [], list) or any(not isinstance(x,str) or '\0' in x for x in (args or [])):
            raise ValueError('args must be literal string arguments')
        child_env = dict(os.environ)
        for k,v in (env or {}).items():
            if not isinstance(k,str) or not isinstance(v,str) or '\0' in k+v or '=' in k:
                raise ValueError('Invalid environment')
            child_env[k] = v
        with self.lock:
            if self.closed:raise ValueError('Local worker is closing')
            self._assert_request_active()
            self._refresh_tasks()
            for old in list(self.interactive):
                if old not in self.tasks:
                    old_process=self.interactive.pop(old)
                    if old_process.stdin and not old_process.stdin.closed:
                        old_process.stdin.close()
            if sum(t['status'] in ('running','unknown') for t in self.tasks.values()) >= 16:
                raise ValueError('Local task capacity reached')
            log_path = str(Path(self.state_dir)/('interactive-'+uuid.uuid4().hex+'.log'))
            with open(log_path, 'wb') as log:
                process,job = spawn([program,*(args or [])], cwd=working_dir, env=child_env,
                                    stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
            task = self._register_task(process, job, 'interactive', log_path, program=program)
            self.interactive[task['task_id']] = process
            return self._task_summary(task)

    def write_stdin(self, task_id, text='', close=False):
        if not isinstance(text,str) or len(text.encode('utf-8')) > 1024*1024 or not isinstance(close,bool):
            raise ValueError('Invalid input or input exceeds 1 MiB')
        with self.lock:
            task = self._task(task_id)
            process = self.interactive.get(task_id)
            if process is None or process.stdin is None or process.stdin.closed:
                raise ValueError('This task has no open interactive input')
            if task_id in self.input_busy:
                raise ValueError('Previous input is still pending; inspect or stop the task, do not resend')
            self.input_busy.add(task_id)
        finished=threading.Event();outcome={}
        request_context = dict(self.context.__dict__)
        def send():
            self.context.__dict__.update(request_context)
            try:
                # The outer write_stdin RPC waits on this thread, so avoid the RPC
                # serialization lock. The gate and task Job fence pending writers.
                with self.lock: self._assert_request_active()
                process.stdin.write(text.encode('utf-8')); process.stdin.flush()
                if close: process.stdin.close()
                outcome.update(bytes_written=len(text.encode('utf-8')),input_closed=close,execution_state='completed')
            except (OSError,ValueError,base.BridgeError) as exc:
                outcome.update(error=type(exc).__name__,execution_state='unknown')
            finally:
                with self.lock:self.input_busy.discard(task_id)
                finished.set()
        threading.Thread(target=send,daemon=True).start()
        if not finished.wait(5):
            return {'task_id':task_id,'execution_state':'unknown','error':'Input pending because the program is not reading; do not resend. Reading output and stopping remain available.'}
        return {'task_id':task_id,**outcome}

    def read_output(self, task_id, offset=0, max_bytes=32000):
        if type(offset) is not int or offset<0 or type(max_bytes) is not int or not 1<=max_bytes<=1024*1024:
            raise ValueError('Invalid offset or max_bytes')
        with self.lock:
            self._refresh_tasks(); task=self._task(task_id); result=self._task_summary(task)
            with open(task['log_path'],'rb') as log:
                log.seek(offset); data=log.read(max_bytes); more=bool(log.read(1))
            result.update(output=data.decode('utf-8',errors='replace'),offset=offset,next_offset=offset+len(data),truncated=more)
            return result

    def admin(self, method, params):
        if method == 'panel_state':
            result = super().check_status()
            with self.activity_lock:
                result.update(activities=list(self.active.values()),recent=self.recent[-30:],desktop_enabled=self.desktop_enabled)
            return result
        if method == 'desktop_enable':
            value=params.get('enabled')
            if type(value) is not bool: raise ValueError('enabled must be boolean')
            self.desktop.set_enabled(value);self.desktop_enabled=value;self.publish()
            return {'desktop_enabled':value}
        if method == 'stop_all_tasks':
            self.desktop.set_enabled(False);self.desktop_enabled=False
            with self.lock:
                self._refresh_tasks()
                results=[self._cancel_task(t) for t in list(self.tasks.values()) if t['status'] in ('running','unknown')]
            self.publish(); return {'tasks':results,'desktop_enabled':False}
        raise ValueError('Unknown panel action')

    def close(self):
        try:
            self.reset_control()
        finally:
            self.desktop.close()
            self.context.local_admin = True
            try: super().close()
            finally: self.context.local_admin = False


class Handler(base.Handler):
    def authorized(self):
        values=self.headers.get_all('Authorization',[])
        if len(values)!=1:
            self.respond(401,{'error':'Unauthorized'});return False
        value=values[0]
        self.is_panel=hmac.compare_digest(value,'Bearer '+self.server.panel_token)
        if not self.is_panel and not hmac.compare_digest(value,'Bearer '+self.server.token):
            self.respond(401,{'error':'Unauthorized'});return False
        return True

    def do_POST(self):
        if not self.authorized(): return
        if self.headers.get('Origin'):
            self.respond(403,{'error':'Browser-origin requests are not allowed'});return
        worker=self.server.worker
        try:
            context=json.loads(self.headers.get('X-Orca-Client','{}'))
        except ValueError:
            context={}
        proofs=self.headers.get_all('X-Orca-Control',[])
        connections=self.headers.get_all('X-Orca-Connection',[])
        worker.begin_request(context, proofs[0] if len(proofs)==1 else None,
                             connections[0] if len(connections)==1 else None)
        if self.path.startswith('/stream/'):
            try:
                with worker.stream_request(self.connection):
                    return base.worker_stream.handle(self, checked_path=base.checked_path,
                        error_type=base.BridgeError,max_metadata=base.MAX_BODY)
            except base.BridgeError as exc:
                self.respond(exc.status,{'error':str(exc)})
            return
        if self.path not in ('/rpc','/panel'):
            self.respond(404,{'error':'Unknown endpoint'});return
        if self.path=='/panel' and not self.is_panel:
            self.respond(403,{'error':'Local panel credential required'});return
        try:
            lengths=self.headers.get_all('Content-Length',[])
            if len(lengths)!=1 or not re.fullmatch('[0-9]+',lengths[0]) or self.headers.get('Transfer-Encoding'):
                raise ValueError('One Content-Length required')
            length=int(lengths[0])
            if length>base.MAX_BODY: raise ValueError('Body exceeds limit')
            body=self.rfile.read(length)
            if len(body)!=length: raise ValueError('Incomplete body')
            request=json.loads(body)
            method=request['method'];params=request.get('params',{})
            result=worker.admin(method,params) if self.path=='/panel' else worker.rpc(method,params)
            self.respond(200,result)
        except base.BridgeError as exc: self.respond(exc.status,{'error':str(exc)})
        except (ValueError,TypeError,KeyError,OSError) as exc: self.respond(400,{'error':str(exc)[:600]})
        except Exception as exc: self.respond(500,{'error':'Local operation failed: '+type(exc).__name__})


def main():
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--config',required=True);args=parser.parse_args()
    config=json.loads(Path(args.config).read_text(encoding='utf-8'))
    base.Handler=Handler
    worker=Worker(config);server=base.BridgeHTTPServer(config['port'],config['token'],worker)
    server.panel_token=config['panel_token']
    atexit.register(worker.close)
    def stop(*unused): threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGINT,stop);signal.signal(signal.SIGTERM,stop)
    worker.publish()
    try: server.serve_forever(poll_interval=.25)
    finally: server.server_close();worker.close()


if __name__=='__main__':main()
