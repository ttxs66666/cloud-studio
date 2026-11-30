"""Owned, portable Windows local-tools backend; NDJSON only on stdout."""
from __future__ import annotations
import argparse,ctypes,hashlib,json,os,secrets,socket,sys,threading,uuid
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from pathlib import Path
from ctypes import wintypes

class Blob(ctypes.Structure):
    _fields_=[('length',wintypes.DWORD),('data',ctypes.POINTER(ctypes.c_ubyte))]

def dpapi(data,protect):
    source=ctypes.create_string_buffer(data);incoming=Blob(len(data),ctypes.cast(source,ctypes.POINTER(ctypes.c_ubyte)));outgoing=Blob()
    crypt=ctypes.WinDLL('crypt32',use_last_error=True);kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    method=crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    method.restype=wintypes.BOOL
    method.argtypes=[ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(Blob)]
    if not method(ctypes.byref(incoming),None,None,None,None,1,ctypes.byref(outgoing)):
        raise RuntimeError('无法读写本 Windows 用户的设备凭据；请在原来的 Windows 账号使用或重新配对。')
    try:return ctypes.string_at(outgoing.data,outgoing.length)
    finally:
        kernel.LocalFree.argtypes=[ctypes.c_void_p];kernel.LocalFree.restype=ctypes.c_void_p
        kernel.LocalFree(outgoing.data)

def atomic(path,data):
    tmp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        tmp.write_bytes(data);os.replace(tmp,path)
    finally:tmp.unlink(missing_ok=True)

# NDJSON errors are directly displayed by the installed frontend. Only known,
# fixed messages may cross that boundary; library exceptions can contain inputs.
PUBLIC_ERRORS=frozenset((
    '请先登记这台电脑。','验证码无效、已使用或尝试次数过多，请查看验证器后重试。',
    '请选择有效的身份验证方式。','身份验证设置未能保存，请检查磁盘后重试。',
    '本机快捷授权开关参数不正确。','请先连接本机工具，再快捷授权。',
    '请先选择“验证器加本机快捷授权”。','这台电脑已有登记记录；不能覆盖。',
    '请输入 1 至 80 个字符的电脑名称。','缺少设备登记凭据。',
    '请先断开本机通道，再配对。','请输入一次性配对码。','请先配对这台电脑。',
    '桌面开关参数不正确。','请先连接本机通道。','请先断开，再改变工作目录。',
    '请选择现有工作文件夹，不要使用程序或配置文件夹。',
    '请求过长。','请求格式不正确。','不支持的操作。',
    '验证器记录无法读取，请在原来的 Windows 账号使用。','验证器已经绑定，无需再次添加。'))
TRANSPORT_ERRORS={
    'Pairing was rejected or unavailable; check the one-use code':'配对未被接受，请检查一次性配对码后重试。',
    'Pairing failed or timed out; code may have been consumed. Request a new code before pairing again':'配对没有确认成功，请先检查状态；需要重试时请使用新配对码。',
    'Device registration was rejected or unavailable':'设备登记未被接受，请稍后重试。',
    'Device registration was not confirmed; retry using this computer\'s saved registration':'设备登记尚未确认成功，请在这台电脑再次点击登记。',
    'A pairing code was recently issued; retry in one minute':'刚刚生成过配对码，请稍等一分钟再试。',
    'Pairing-code authorization rejected or service unavailable':'暂时无法生成配对码，请检查连接后重试。',
    'Pairing-code request failed or timed out; retry after one minute':'配对码请求超时，请稍等一分钟再试。'}

def public_error(exc):
    if isinstance(exc,ChannelError):return str(exc)
    message=str(exc)
    return message if message in PUBLIC_ERRORS else TRANSPORT_ERRORS.get(message,'本机操作未完成，请检查输入和连接状态后重试。')


class ChannelError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def channel_operation(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        # Never hold the status lock during network waits or worker cleanup.
        with self.operation_lock:
            if self.closed:
                raise ChannelError('CHANNEL_CLOSED', '此工作台的本机通道已经关闭。')
            return method(self, *args, **kwargs)
    return call

class Backend:
    def __init__(self,root,origin,*,totp_store=None,channel_id='orca',desktop_arbiter=None,identity_root=None):
        relay_dir = Path(__file__).resolve().parents[2] / 'relay'
        if relay_dir.is_dir() and str(relay_dir) not in sys.path:
            sys.path.insert(0, str(relay_dir))
        import client_transport
        self.transport=client_transport;self.origin=client_transport._origin(origin)
        self.root=Path(root).resolve();self.private=self.root/'private';self.state_dir=self.root/'state'
        self.private.mkdir(parents=True,exist_ok=True);self.state_dir.mkdir(parents=True,exist_ok=True)
        self.lock=threading.RLock();self.operation_lock=threading.RLock();self.worker=None;self.server=None;self.thread=None;self.stop_event=None
        if channel_id not in ('orca','t3'):raise ChannelError('CHANNEL_NOT_ALLOWED','此工作台不可使用本机通道。')
        self.channel_id=channel_id;self.relay_prefix='/_pc' if channel_id=='orca' else '/_pc_t3'
        self.desktop_arbiter=desktop_arbiter;self.identity_root=Path(identity_root or self.root).resolve()
        self.closed=False;self.state='stopped';self.error=None;self.pairing=None;self.epoch=None
        self.active_route='direct';self.transport_protocol=2;self.reconnect_count=0;self.last_rtt_ms=None;self.connected_since=None;self.direct_lane_active=False
        self.settings_path=self.root/'settings.json';self.credentials=self.private/'device.dpapi'
        from totp_store import TotpStore
        self.totp=totp_store if totp_store is not None else TotpStore(self.private/'authenticator.dpapi',lambda data:dpapi(data,True),lambda data:dpapi(data,False))
        self.settings={'installation_id':uuid.uuid4().hex,'name':socket.gethostname(),'workspace':str(self.root/'workspaces'),
                       'auth_mode':'totp'}
        if self.settings_path.is_file():
            stored=json.loads(self.settings_path.read_text(encoding='utf-8'))
            for key in self.settings:self.settings[key]=stored.get(key,self.settings[key])
        from control_gate import ControlGate
        if self.settings['auth_mode'] not in ControlGate.MODES:
            self.settings['auth_mode']='totp'
        uuid.UUID(self.settings['installation_id']);Path(self.settings['workspace']).mkdir(parents=True,exist_ok=True)
        self._save_settings()
        if self.credentials.exists():
            try:
                self.pairing=json.loads(dpapi(self.credentials.read_bytes(),False))
                if self.pairing['origin']!=self.origin:raise ValueError()
            except Exception:
                self.pairing=None;self.error='此 Windows 用户无法读取配对记录，或服务器地址已改变。请重新配对。'

    def _save_settings(self):atomic(self.settings_path,json.dumps(self.settings,ensure_ascii=False,indent=2).encode('utf-8'))

    def status(self):
        with self.lock:
            result={'state':self.state,'paired':bool(self.pairing),'device_id':self.pairing['deviceId'] if self.pairing else '',
                    'device_name':self.settings['name'],'workspace':self.settings['workspace'],'desktop_enabled':False,
                    'activities':[],'tasks':[],'recent':[],'error':self.error,'epoch':self.epoch,
                    'route_mode':'direct','active_route':self.active_route,
                    'transport_protocol':self.transport_protocol,'reconnect_count':self.reconnect_count,
                    'last_rtt_ms':self.last_rtt_ms,'connected_since':self.connected_since,
                    'direct_lane_active':self.direct_lane_active}
            from control_gate import ControlGate
            result.update(ControlGate(ValueError,self.totp,self.settings['auth_mode']).status())
            worker=self.worker
        if worker:
            live=worker.admin('panel_state',{})
            result.update({key:live[key] for key in ('desktop_enabled','activities','tasks','recent') if key in live})
            result.update(worker.local_control_status())
        if self.desktop_arbiter:result.update(self.desktop_arbiter.status())
        return result

    def probe_routes(self):
        return self.transport.probe_routes(self.origin)

    def totp_setup(self):
        if not self.pairing:raise ValueError('请先登记这台电脑。')
        return self.totp.setup(self.settings['name'],self.settings['installation_id'])

    def totp_confirm(self,code):
        if not self.totp.verify(code,confirm=True):
            raise ValueError('验证码无效、已使用或尝试次数过多，请查看验证器后重试。')
        return self.status()

    @channel_operation
    def reset_control(self):
        if self.worker:self.worker.reset_control(keep_connection=True)
        return self.status()

    @channel_operation
    def set_auth_mode(self,mode):
        from control_gate import ControlGate
        if mode not in ControlGate.MODES:
            raise ValueError('请选择有效的身份验证方式。')
        with self.lock:
            previous=self.settings['auth_mode']
            if mode==previous:return self.status()
            if self.worker:self.worker.set_auth_mode(mode)
            self.settings['auth_mode']=mode
            try:self._save_settings()
            except OSError:
                self.settings['auth_mode']=previous
                if self.worker:self.worker.set_auth_mode(previous)
                raise ValueError('身份验证设置未能保存，请检查磁盘后重试。') from None
        return self.status()

    @channel_operation
    def set_local_access(self,enabled):
        if type(enabled) is not bool:raise ValueError('本机快捷授权开关参数不正确。')
        with self.lock:
            if not self.worker or self.stop_event is None or self.stop_event.is_set():
                raise ValueError('请先连接本机工具，再快捷授权。')
            self.worker.set_local_access(enabled)
        return self.status()

    @channel_operation
    def register_device(self,name,registration_key):
        if self.worker or self.pairing or self.credentials.exists():
            raise ValueError('这台电脑已有登记记录；不能覆盖。')
        if not isinstance(name,str) or not name.strip() or len(name.strip())>80:
            raise ValueError('请输入 1 至 80 个字符的电脑名称。')
        if not isinstance(registration_key,str) or not registration_key:
            raise ValueError('缺少设备登记凭据。')
        pending=self.private/'registration.dpapi'
        if pending.exists():
            token=dpapi(pending.read_bytes(),False).decode('ascii')
        else:
            token=secrets.token_urlsafe(32)
            atomic(pending,dpapi(token.encode('ascii'),True))
        extra={'relay_prefix':self.relay_prefix} if self.channel_id!='orca' else {}
        pair=self.transport.register_device(self.origin,registration_key,self.settings['installation_id'],name.strip(),token,**extra)
        pair['origin']=self.origin
        atomic(self.credentials,dpapi(json.dumps(pair).encode('utf-8'),True))
        pending.unlink(missing_ok=True)
        self.settings['name']=name.strip();self._save_settings();self.pairing=pair;self.error=None
        return self.status()

    @channel_operation
    def pair(self,code,name):
        if self.worker:raise ValueError('请先断开本机通道，再配对。')
        if not isinstance(code,str) or not 4<=len(code)<=256:raise ValueError('请输入一次性配对码。')
        if not isinstance(name,str) or not name.strip() or len(name.strip())>80:raise ValueError('请输入 1 至 80 个字符的电脑名称。')
        extra={'relay_prefix':self.relay_prefix} if self.channel_id!='orca' else {}
        pair=self.transport.pair(self.origin,code.strip(),self.settings['installation_id'],name.strip(),**extra)
        pair['origin']=self.origin
        atomic(self.credentials,dpapi(json.dumps(pair).encode('utf-8'),True))
        self.settings['name']=name.strip();self._save_settings();self.pairing=pair;self.error=None
        return self.status()

    def _transport_state(self,value,worker=None,event=None):
        with self.lock:
            # A late callback from an explicitly stopped service cannot touch its successor.
            if worker is not None and (self.worker is not worker or self.stop_event is not event):return
            state=value.get('state','error')
            active=self.stop_event is not None and not self.stop_event.is_set()
            if not active:return
            if self.worker:
                if state in ('authorization_rejected','error','stopped'):
                    self.worker.reset_control()
                else:
                    # Fence stale transport requests without discarding an existing grant/job.
                    self.worker.transport_changed(value.get('connection_id') if state=='connected' else None)
            self.state=state if state in ('connecting','connected','reconnecting','stopped') else 'error'
            self.epoch=value.get('epoch',self.epoch)
            if 'active_route' in value:self.active_route=value['active_route']
            if 'transport_protocol' in value:self.transport_protocol=value['transport_protocol']
            if 'reconnect_count' in value:self.reconnect_count=value['reconnect_count']
            if 'last_rtt_ms' in value:self.last_rtt_ms=value['last_rtt_ms']
            if 'connected_since' in value:self.connected_since=value['connected_since']
            if 'direct_lane_active' in value:self.direct_lane_active=bool(value['direct_lane_active'])
            self.error=None if self.state!='error' else ('本机设备授权已失效，请重新配对。' if state=='authorization_rejected' else '本机通道连接失败，请稍后重试。')

    @channel_operation
    def new_pair_code(self):
        if not self.pairing:raise ValueError('请先配对这台电脑。')
        extra={'relay_prefix':self.relay_prefix} if self.channel_id!='orca' else {}
        return self.transport.issue_code(self.origin,self.pairing['deviceToken'],**extra)

    @channel_operation
    def connect(self):
        if self.worker:return self.status()
        if not self.pairing:raise ValueError('请先登记这台电脑。')
        import worker as local
        token=secrets.token_urlsafe(48);panel_token=secrets.token_urlsafe(48)
        config={'workspace':self.settings['workspace'],'state_dir':str(self.state_dir),'desktop_enabled':False,'token':token,'panel_token':panel_token,
                'totp_store':self.totp,'auth_mode':self.settings['auth_mode'],
                'desktop_arbiter':self.desktop_arbiter,'channel_id':self.channel_id}
        local.base.Handler=local.Handler
        worker=local.Worker(config)
        try:server=local.base.BridgeHTTPServer(0,token,worker);server.panel_token=panel_token
        except BaseException:worker.close();raise
        event=threading.Event()
        with self.lock:
            self.worker=worker;self.server=server;self.stop_event=event;self.state='connecting';self.error=None;self.epoch=None
            self.reconnect_count=0;self.last_rtt_ms=None;self.connected_since=None;self.direct_lane_active=False
            self.active_route='direct'
        threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.2},daemon=True).start()
        config={'base_url':self.origin,'route_mode':'direct',
                'device_id':self.pairing['deviceId'],'device_token':self.pairing['deviceToken'],
                'local_port':server.server_address[1],'local_token':token,'relay_prefix':self.relay_prefix}
        def run():
            notify=lambda value:self._transport_state(value,worker,event)
            try:self.transport.run(config,event,notify)
            except BaseException:notify({'state':'error'})
        self.thread=threading.Thread(target=run,daemon=True);self.thread.start()
        return self.status()

    @channel_operation
    def disconnect(self):
        with self.lock:
            event,worker,server,thread=self.stop_event,self.worker,self.server,self.thread
            self.state='stopping'
            if event:event.set()
        try:
            try:
                if worker:worker.close()
            finally:
                try:
                    if server:server.shutdown();server.server_close()
                finally:
                    if thread:thread.join(timeout=6)
        finally:
            with self.lock:
                self.worker=None;self.server=None;self.thread=None;self.stop_event=None;self.epoch=None;self.state='stopped';self.error=None
        return self.status()

    @channel_operation
    def desktop(self,enabled):
        if type(enabled) is not bool:raise ValueError('桌面开关参数不正确。')
        if not self.worker or self.state!='connected':raise ValueError('请先连接本机通道。')
        self.worker.admin('desktop_enable',{'enabled':enabled});return self.status()

    @channel_operation
    def stop_tasks(self):
        if self.worker:self.worker.admin('stop_all_tasks',{})
        return self.status()

    @channel_operation
    def set_workspace(self,path):
        if self.worker:raise ValueError('请先断开，再改变工作目录。')
        dest=Path(path).resolve()
        protected=(self.root,self.identity_root)
        if not dest.is_dir() or any(dest==root or any(dest.is_relative_to(root/name) for name in ('private','backend','state','channels')) for root in protected):
            raise ValueError('请选择现有工作文件夹，不要使用程序或配置文件夹。')
        self.settings['workspace']=str(dest);self._save_settings();return self.status()

    def close(self):
        with self.operation_lock:
            if not self.closed:
                try:self.disconnect()
                finally:self.closed=True


LEGACY_METHODS=frozenset(('status','pair','register_device','totp_setup','totp_confirm','reset_control',
    'set_auth_mode','set_local_access','new_pair_code','connect','disconnect','desktop','stop_tasks','set_workspace','probe_routes'))
CHANNEL_METHODS={
    'channel_status':'status','channel_connect':'connect','channel_disconnect':'disconnect',
    'channel_register_device':'register_device','channel_set_workspace':'set_workspace',
    'channel_set_auth_mode':'set_auth_mode','channel_set_local_access':'set_local_access',
    'channel_reset_control':'reset_control','channel_stop_tasks':'stop_tasks','channel_desktop':'desktop',
    'channel_probe_routes':'probe_routes'}
READ_METHODS=frozenset(('capabilities','channels_status','channel_status','status','probe_routes','channel_probe_routes'))


def parse_channels(value):
    # The native account layer authorizes whether the second channel is offered.
    # This local switch cannot select another root, tenant, endpoint or identity.
    if value not in ('orca','orca,t3'):
        raise ValueError('工作台通道参数不正确。')
    return tuple(value.split(','))


class ChannelBackend:
    """One root owner, one TOTP store; independently owned Backend children."""
    def __init__(self,root,origin,channels=('orca',)):
        if tuple(channels) not in (('orca',),('orca','t3')):
            raise ChannelError('CHANNEL_NOT_ALLOWED','此工作台不可使用本机通道。')
        from desktop_arbiter import DesktopArbiter
        self.root=Path(root).resolve();self.channels={};self.closed=False
        self.desktop_arbiter=DesktopArbiter() if len(channels)>1 else None
        try:
            original=Backend(self.root,origin,desktop_arbiter=self.desktop_arbiter,identity_root=self.root)
            self.channels['orca']=original;self.totp=original.totp
            if 't3' in channels:
                self.channels['t3']=Backend(self.root/'channels'/'t3',origin,totp_store=self.totp,
                    channel_id='t3',desktop_arbiter=self.desktop_arbiter,identity_root=self.root)
        except BaseException:
            self.close()
            raise

    def channel(self,channel_id):
        if not isinstance(channel_id,str) or channel_id not in self.channels:
            raise ChannelError('CHANNEL_NOT_ALLOWED','此工作台不可使用本机通道。')
        return self.channels[channel_id]

    def capabilities(self):
        return {'api_version':2,'features':['channels-v1','shared-totp','desktop-arbiter'],
                'allowed_channels':list(self.channels)}

    def channel_status(self,channel_id):
        return {**self.channel(channel_id).status(),'channel_id':channel_id}

    def channels_status(self):
        return {'api_version':2,'totp_configured':self.totp.configured,
                'channels':{key:self.channel_status(key) for key in self.channels}}

    def dispatch(self,method,params):
        if self.closed:raise ChannelError('CHANNEL_CLOSED','本机工具服务已经关闭。')
        if method in CHANNEL_METHODS:
            arguments=dict(params)
            channel_id=arguments.pop('channel_id',None)
            runtime=self.channel(channel_id)
            result=getattr(runtime,CHANNEL_METHODS[method])(**arguments)
            return {**result,'channel_id':channel_id}
        if method in ('capabilities','channels_status'):
            return getattr(self,method)(**params)
        if method=='totp_setup':
            if params:raise ValueError('请求格式不正确。')
            # Setup remains identity-wide even when T3 was registered first.
            runtime=next((item for item in self.channels.values() if item.pairing),self.channels['orca'])
            return runtime.totp_setup()
        if method in LEGACY_METHODS:
            return getattr(self.channels['orca'],method)(**params)
        raise ValueError('不支持的操作。')

    def close(self):
        if self.closed:return
        self.closed=True;failure=None
        for runtime in self.channels.values():
            try:runtime.close()
            except Exception as exc:failure=exc
        if failure:raise failure


def response_error(request_id,exc):
    return {'id':request_id,'ok':False,'error':public_error(exc)[:200],
            'error_code':exc.code if isinstance(exc,ChannelError) else 'LOCAL_OPERATION_FAILED'}


class NdjsonService:
    """Per-channel mutation queues; independent reads and atomic response lines.

    Legacy single-channel clients retain sequential responses. Dual clients use
    request IDs for completion; a timeout never retries or terminates a channel.
    """
    def __init__(self,backend,output,*,concurrent=False):
        self.backend,self.output,self.concurrent=backend,output,concurrent
        self.write_lock=threading.Lock();self.pending_lock=threading.Lock();self.pending=set()
        self.slots=threading.BoundedSemaphore(64)
        self.queues={key:ThreadPoolExecutor(max_workers=1,thread_name_prefix='local-'+key)
                     for key in backend.channels} if concurrent else {}
        self.reads=ThreadPoolExecutor(max_workers=4,thread_name_prefix='local-status') if concurrent else None
        self.identity=ThreadPoolExecutor(max_workers=1,thread_name_prefix='local-identity') if concurrent else None

    def write(self,response):
        with self.write_lock:
            self.output.write(json.dumps(response,ensure_ascii=False)+'\n');self.output.flush()

    def execute(self,request_id,method,params):
        try:
            result=self.backend.dispatch(method,params)
            response={'id':request_id,'ok':True,'result':result}
        except Exception as exc:
            response=response_error(request_id,exc)
        try:self.write(response)
        finally:
            if self.concurrent:
                with self.pending_lock:self.pending.discard(request_id)
                self.slots.release()

    def submit(self,request_id,method,params):
        if method not in LEGACY_METHODS and method not in CHANNEL_METHODS and method not in ('capabilities','channels_status'):
            raise ValueError('不支持的操作。')
        if method in CHANNEL_METHODS:
            channel=params.get('channel_id')
            self.backend.channel(channel)  # Reject missing/unknown IDs before queueing.
        else:channel='orca'
        if not self.concurrent:
            self.execute(request_id,method,params);return
        with self.pending_lock:
            if request_id in self.pending:
                raise ChannelError('INVALID_REQUEST','请求编号正在使用，请等待原操作完成。')
            if not self.slots.acquire(blocking=False):
                raise ChannelError('CHANNEL_BUSY','本机操作正在处理中，请稍后查看状态。')
            self.pending.add(request_id)
        queue=self.reads if method in READ_METHODS else self.identity if method in ('totp_setup','totp_confirm') else self.queues[channel]
        try:queue.submit(self.execute,request_id,method,params)
        except BaseException:
            with self.pending_lock:self.pending.discard(request_id)
            self.slots.release();raise

    def drain(self):
        # Stop accepting requests before draining. Status jobs have no mutation
        # dependencies; all mutations finish before process-wide shutdown.
        for queue in [*self.queues.values(),self.identity,self.reads]:
            if queue:queue.shutdown(wait=True)

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--service',action='store_true');parser.add_argument('--root',required=True);parser.add_argument('--origin',required=True);parser.add_argument('--channels',default='orca',choices=('orca','orca,t3'));args=parser.parse_args()
    if not args.service:raise SystemExit('Use --service')
    if hasattr(sys.stdin,'reconfigure'):sys.stdin.reconfigure(encoding='utf-8')
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8',line_buffering=True)
    # One backend owns this PC configuration. The launcher places us in its Job before releasing startup.
    kernel=ctypes.WinDLL('kernel32',use_last_error=True);kernel.CreateMutexW.argtypes=[ctypes.c_void_p,wintypes.BOOL,wintypes.LPCWSTR];kernel.CreateMutexW.restype=wintypes.HANDLE
    name='Local\\CloudStudioBackend-'+hashlib.sha256(str(Path(args.root).resolve()).casefold().encode()).hexdigest()[:24]
    mutex=kernel.CreateMutexW(None,False,name)
    if not mutex or ctypes.get_last_error()==183:raise SystemExit('本机工具已在另一个窗口打开。')
    backend=None;service=None
    try:
        channels=parse_channels(args.channels)
        backend=ChannelBackend(args.root,args.origin,channels)
        service=NdjsonService(backend,sys.stdout,concurrent=len(channels)>1)
        while True:
            line=sys.stdin.readline(65537)
            if not line:break
            request_id=None;method=None
            try:
                if len(line)>65536 or not line.endswith('\n'):raise ValueError('请求过长。')
                request=json.loads(line)
                if not isinstance(request,dict):raise ValueError('请求格式不正确。')
                candidate_id=request.get('id');method=request.get('method');params=request.get('params')
                if params is None:params={}
                if type(candidate_id) not in (str,int) or not isinstance(params,dict) or not isinstance(method,str):raise ValueError('请求格式不正确。')
                request_id=candidate_id
                if method=='shutdown':
                    if params:raise ValueError('请求格式不正确。')
                    service.drain();backend.close();service.write({'id':request_id,'ok':True,'result':{'state':'stopped'}});break
                service.submit(request_id,method,params)
            except Exception as exc:
                service.write(response_error(request_id,exc))
    finally:
        if service:service.drain()
        if backend:backend.close()
        kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle(mutex)

if __name__=='__main__':main()
