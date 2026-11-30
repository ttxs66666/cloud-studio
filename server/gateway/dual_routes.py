"""Route existing opaque credentials to fixed instances; never proxy arbitrary URLs."""
from __future__ import annotations
import asyncio
import base64
import binascii
import json
import re
from urllib.parse import parse_qs, urlsplit
from aiohttp import ClientSession, ClientTimeout, TCPConnector, UnixConnector, WSMsgType, WSServerHandshakeError, web

MAX_CONNECTIONS = 64
HANDSHAKE_TIMEOUT = 10
PC_PAIR_TOKEN = re.compile(r'[A-Za-z0-9_-]{43}')
T3_PAIR_FRAGMENT = re.compile(r'token=[23456789ABCDEFGHJKLMNPQRSTUVWXYZ]{12}')
ROUTE_KINDS = ('connect', 'pc', 'pair', 'pc_t3', 'pair_t3')


class DualRoutes:
    def __init__(self, gateway, reject, digest, public_ui_shells):
        self.g, self.reject, self.digest = gateway, reject, digest
        self.public_ui_shells = public_ui_shells
        self.clients, self.sockets = {}, set()
        self.pending_sockets = 0
        gateway.db.execute('CREATE TABLE IF NOT EXISTS route_hints(kind TEXT NOT NULL,hash TEXT NOT NULL,instance TEXT NOT NULL,PRIMARY KEY(kind,hash))')
        for kind, rows in gateway.config.get('routeSeeds', {}).items():
            if kind not in ROUTE_KINDS:
                raise ValueError('Invalid route seed kind')
            for hashed, instance in rows.items():
                self.remember(kind, hashed, instance)

    def workbenches(self, instance):
        entry = self.g.instances[instance]
        origin = entry['origin']
        rows = []
        if entry.get('kind') != 't3':
            rows.append(dict(id='orca', kind='orca', displayName='Orca', origin=origin, localChannel='orca', mobilePairing=True))
        if self.g.t3_config(instance) is not None:
            rows.append(dict(id='t3', kind='t3', displayName='T3 Code', origin=origin, localChannel='t3', mobilePairing=True))
        return rows

    def remember(self, kind, hashed, instance):
        if kind not in ROUTE_KINDS or not isinstance(hashed,str) or not re.fullmatch('[a-f0-9]{64}', hashed) or instance not in self.g.instances:
            raise ValueError('Invalid route hint')
        previous = self.g.db.execute('SELECT instance FROM route_hints WHERE kind=? AND hash=?', (kind, hashed)).fetchone()
        if previous and previous['instance'] != instance:
            raise self.reject(503, 'ambiguous_route')
        self.g.db.execute('INSERT OR IGNORE INTO route_hints VALUES(?,?,?)', (kind, hashed, instance))
        self.g.db.commit()

    def lookup(self, kind, credential):
        if not isinstance(credential, str) or not 16 <= len(credential) <= 256:
            raise self.reject()
        row = self.g.db.execute('SELECT instance FROM route_hints WHERE kind=? AND hash=?', (kind, self.digest(credential))).fetchone()
        if not row or row['instance'] not in self.g.instances:
            raise self.reject()
        return row['instance']

    def remember_response(self, instance, path, data, raw, *, isolated_t3=False):
        if path not in ('/_pc/register', '/_access/launch') and not (isolated_t3 and path == '/_pc_t3/register'):
            return
        try:
            body = json.loads(raw)
            if not isinstance(body,dict):raise ValueError()
            if path in ('/_pc/register', '/_pc_t3/register'):
                if body.get('deviceId'):
                    token=data.get('deviceToken')
                    if not isinstance(token,str) or not 32<=len(token)<=256:raise ValueError()
                    self.remember('pc_t3' if isolated_t3 else 'pc', self.digest(token), instance)
                return
            pair_url = body.get('pairingUrl')
            if not pair_url:
                return
            if not isinstance(pair_url,str) or any(ord(c)<32 or ord(c)==127 for c in pair_url):raise ValueError()
            pair = urlsplit(pair_url)
            if pair.scheme != 'orca' or pair.netloc != 'pair' or pair.path or pair.fragment:
                raise ValueError()
            parts=parse_qs(pair.query,strict_parsing=True,keep_blank_values=True)
            if set(parts)!={'code'} or len(parts['code'])!=1:raise ValueError()
            code=parts['code'][0]
            if not 1<=len(code)<=131072 or not re.fullmatch('[A-Za-z0-9_-]+={0,2}',code):raise ValueError()
            offer=json.loads(base64.b64decode(code+'='*(-len(code)%4),altchars=b'-_',validate=True))
            if not isinstance(offer,dict) or not isinstance(offer.get('endpoint'),str):raise ValueError()
            endpoint=urlsplit(offer['endpoint'])
            origin=urlsplit(self.g.instances[instance]['origin'])
            match=re.fullmatch('/_connect/([a-f0-9]{64})',endpoint.path)
            if endpoint.scheme!='wss' or endpoint.netloc!=origin.netloc or not match or endpoint.query or endpoint.fragment or endpoint.username or endpoint.password:
                raise ValueError()
        except (ValueError,TypeError,KeyError,UnicodeError,binascii.Error):
            raise self.reject(502, 'invalid_pairing')
        self.remember('connect', self.digest(match[1]), instance)

    def rewrite_ui_response(self, instance, path, raw, *, scope=None):
        if not self.g.config.get('sharedOriginRouting') or path != '/_access/launch':
            return raw
        entry = self.g.instances[instance]
        isolated = 'publicUiShell' in entry
        shell = self.public_ui_shells.get(entry.get('publicUiShell', instance))
        if shell is None:
            if isolated or any(key != instance and value['origin'] == entry['origin'] for key, value in self.g.instances.items()):
                raise self.reject(502, 'invalid_entry')
            return raw
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError()
            if 'url' not in body and not isolated:
                return raw
            url = body.get('url')
            if not isinstance(url, str) or any(ord(c) < 32 or ord(c) == 127 for c in url):
                raise ValueError()
            parsed, origin = urlsplit(url), urlsplit(entry['origin'])
            if (parsed.scheme != 'https' or parsed.netloc != origin.netloc or parsed.username or parsed.password
                    or parsed.path not in ('', '/') or parsed.query):
                raise ValueError()
            if isolated and scope == 'runtime':
                offer = body.get('pairingUrl')
                if parsed.fragment:
                    if (not isinstance(offer, str) or not offer
                            or parse_qs(parsed.fragment, strict_parsing=True) != {'pairing': [offer]}):
                        raise ValueError()
                elif body.get('claimed') is not True or offer != '':
                    raise ValueError()
            # Fragments carry the official encrypted pair offer. Preserve these
            # exact characters; the cookie-only selector is not an auth token.
            body['url'] = entry['origin'] + shell + ('#' + parsed.fragment if parsed.fragment else '')
            return json.dumps(body, ensure_ascii=False).encode('utf-8')
        except (ValueError, TypeError, UnicodeError):
            raise self.reject(502, 'invalid_entry') from None

    def client(self, upstream):
        if upstream not in self.clients:
            connector = UnixConnector(path=upstream[5:], limit=96) if upstream.startswith('unix:') else TCPConnector(limit=96)
            self.clients[upstream] = ClientSession(connector=connector, trust_env=False, timeout=ClientTimeout(total=None, sock_connect=5))
        return self.clients[upstream]

    @staticmethod
    def url(upstream, path):
        return ('http://localhost' if upstream.startswith('unix:') else upstream.rstrip('/')) + path

    def bearer(self, request):
        values = request.headers.getall('Authorization', [])
        if len(values) != 1 or not values[0].startswith('Bearer ') or not 32 <= len(values[0][7:]) <= 256:
            raise self.reject()
        return values[0][7:]

    async def websocket(self, request):
        _, ip = self.g.peer(request, mobile=True)
        self.g.rate.check('ws-ip', ip, 120)
        if request.query_string and (not request.path.startswith('/_connect/') or list(request.query.items()) != [('orca-client', 'web')]):
            raise self.reject(400, 'invalid_request')
        is_t3 = request.path == '/_pc_t3/connect'
        if request.path.startswith('/_connect/'):
            raw = request.match_info['key']
            if not re.fullmatch('[a-f0-9]{64}', raw):
                raise self.reject()
            instance = self.lookup('connect', raw)
            upstream = self.g.instances[instance]['accessUpstream']
            headers = {'X-Orca-Client-IP': ip}
        else:
            raw = self.bearer(request)
            instance = self.lookup('pc_t3' if is_t3 else 'pc', raw)
            if (self.g.instances[instance].get('kind') == 't3') != is_t3:
                raise self.reject()
            upstream = self.g.instances[instance]['relayUpstream']
            headers = {'Authorization': 'Bearer ' + raw}
        if urlsplit(self.g.instances[instance]['origin']).netloc != request.host:
            raise self.reject()
        headers.update(Host=request.host)
        if 'Origin' in request.headers:
            headers['Origin'] = request.headers['Origin']
        # Reserve before the first handshake await: slow upstreams cannot create
        # an uncounted, unbounded set of sockets. Streaming has no total timeout.
        if len(self.sockets)+self.pending_sockets>=MAX_CONNECTIONS:
            raise self.reject(429,'connection_limit')
        self.pending_sockets+=1;reserved=True
        front=back=None
        try:
            try:
                path = '/_pc/connect' if is_t3 else request.path_qs
                back = await asyncio.wait_for(self.client(upstream).ws_connect(self.url(upstream, path), headers=headers, autoping=False, autoclose=False, compress=0, max_msg_size=32*1024*1024),HANDSHAKE_TIMEOUT)
            except WSServerHandshakeError as exc:
                raise self.reject(403 if exc.status in (401, 403) else 502, 'connection_unavailable') from None
            except Exception:
                raise self.reject(502, 'connection_unavailable') from None
            front = web.WebSocketResponse(autoping=False, autoclose=False, compress=False, max_msg_size=32*1024*1024)
            await front.prepare(request)
            self.sockets.add((front, back))
            self.pending_sockets-=1;reserved=False
            jobs = [asyncio.create_task(self.pump(front, back)), asyncio.create_task(self.pump(back, front))]
            try:
                await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in jobs:
                    task.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
        finally:
            if reserved:self.pending_sockets-=1
            self.sockets.discard((front, back))
            if back is not None:await back.close()
            if front is not None:await front.close()
        return front

    @staticmethod
    async def pump(source, target):
        while True:
            message = await source.receive()
            if message.type == WSMsgType.TEXT:
                await target.send_str(message.data)
            elif message.type == WSMsgType.BINARY:
                await target.send_bytes(message.data)
            elif message.type == WSMsgType.PING:
                await target.ping(message.data)
            elif message.type == WSMsgType.PONG:
                await target.pong(message.data)
            elif message.type == WSMsgType.CLOSE:
                reason=str(message.extra or '').encode('utf-8')[:120].decode('utf-8','ignore').encode('utf-8')
                await target.close(code=message.data if isinstance(message.data, int) else 1000, message=reason)
                return
            else:
                return

    async def pc_pair(self, request):
        _, ip = self.g.peer(request)
        self.g.rate.check('pc-pair-ip', ip, 60)
        data, headers = None, {'Host': request.host}
        is_t3 = request.path.startswith('/_pc_t3/')
        issue = request.path.endswith('/pair-code')
        pc_kind, pair_kind = ('pc_t3', 'pair_t3') if is_t3 else ('pc', 'pair')
        if issue:
            credential = self.bearer(request)
            instance = self.lookup(pc_kind, credential)
            if await request.read():
                raise self.reject(400, 'invalid_request')
            headers['Authorization'] = 'Bearer ' + credential
        else:
            data = await self.g.body(request)
            code = data.get('code')
            instance = self.lookup(pair_kind, code)
        entry = self.g.instances[instance]
        if not issue and (is_t3 or 'publicUiShell' in entry) and not PC_PAIR_TOKEN.fullmatch(code):
            raise self.reject()
        if urlsplit(entry['origin']).netloc != request.host or (entry.get('kind') == 't3') != is_t3:
            raise self.reject()
        upstream = entry['relayUpstream']
        path = '/_pc/pair-code' if issue else '/_pc/pair'
        async with self.client(upstream).post(self.url(upstream, path), json=data, headers=headers, allow_redirects=False, timeout=ClientTimeout(total=25)) as response:
            raw = await response.content.read(65537)
            if len(raw) > 65536 or 300 <= response.status < 400:
                raise self.reject(502, 'invalid_response')
            if 200 <= response.status < 300:
                result = json.loads(raw)
                if issue:
                    code = result['code']
                    if (is_t3 or 'publicUiShell' in entry) and (not isinstance(code, str) or not PC_PAIR_TOKEN.fullmatch(code)):
                        raise self.reject(502, 'invalid_pairing')
                    self.remember(pair_kind, self.digest(code), instance)
                else:
                    token = result.get('deviceToken')
                    if not isinstance(token, str) or not 32 <= len(token) <= 256:
                        raise self.reject(502, 'invalid_pairing')
                    self.remember(pc_kind, self.digest(token), instance)
            return web.Response(body=raw, status=response.status, content_type='application/json')

    async def t3_launch(self, request):
        _, ip = self.g.peer(request)
        credential = self.bearer(request)
        instance, row = self.g.resolve_credential(request, credential)
        config = self.g.t3_config(instance)
        if row is None or config is None:
            raise self.reject()
        data = await self.g.body(request)
        if set(data) != {'installationId', 'scope'} or data['scope'] not in ('runtime', 'mobile'):
            raise self.reject(400, 'invalid_request')
        import uuid
        try:
            installation = str(uuid.UUID(data['installationId']))
        except (ValueError, TypeError, AttributeError):
            raise self.reject(400, 'invalid_installation') from None
        self.g.rate.check('t3-ip', ip, 30)
        self.g.rate.check('t3-account', row['account'], 20)
        async with self.g.lock:
            # The request body and lock may both await: reject credentials that
            # expired or were revoked since the initial authorization check.
            instance, row = self.g.resolve_credential(request, credential)
            if row is None or self.g.t3_config(instance) is not config:
                raise self.reject()
            if data['scope'] == 'runtime':
                # Older clients regenerate their ID when restoring a session.
                # Retain its existing upstream identity, or allocate one once.
                bound = self.g.db.execute(
                    'SELECT installation FROM bindings WHERE session=? AND scope=?',
                    (row['hash'], 't3:runtime')).fetchone()
                installation = bound['installation'] if bound else str(uuid.uuid4())
            self.g.bind(row, 't3:' + data['scope'], installation)
        upstream = config['pairUpstream']
        try:
            async with self.client(upstream).post(self.url(upstream, '/launch'), json={'scope': data['scope'], 'installationId': installation}, headers={'Authorization': 'Bearer ' + config['pairKey']}, timeout=ClientTimeout(total=35), allow_redirects=False) as response:
                if response.status != 200:
                    raise self.reject(503, 't3_unavailable')
                raw = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    raw.extend(chunk)
                    if len(raw) > 512 * 1024:
                        raise self.reject(503, 't3_unavailable')
        except (OSError, asyncio.TimeoutError):
            raise self.reject(503, 't3_unavailable') from None
        if self.g.access(credential, instance) is None:
            raise self.reject()
        # Only the helper's fixed public origin and official pair endpoint can leave this boundary.
        try:
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError()
            fragments = []
            for key, path in (('url', '/_t3/pair'), ('pairingUrl', '/pair')):
                url = result.get(key, '')
                parsed = urlsplit(url)
                actual_url = f'https://{request.host}{path}#{parsed.fragment}'
                if url != actual_url or not parsed.fragment.startswith('token='):
                    raise ValueError()
                if config.get('kind') == 't3' and not T3_PAIR_FRAGMENT.fullmatch(parsed.fragment):
                    raise ValueError()
                fragments.append(parsed.fragment)
            if fragments[0] != fragments[1]:
                raise ValueError()
        except (TypeError, ValueError, UnicodeError, RecursionError):
            raise self.reject(502, 'invalid_pairing') from None
        return web.json_response(result)

    def add_routes(self, app):
        app.router.add_get('/_connect/{key}', self.websocket)
        app.router.add_get('/_pc/connect', self.websocket)
        app.router.add_post('/_pc/pair', self.pc_pair)
        app.router.add_post('/_pc/pair-code', self.pc_pair)
        app.router.add_get('/_pc_t3/connect', self.websocket)
        app.router.add_post('/_pc_t3/pair', self.pc_pair)
        app.router.add_post('/_pc_t3/pair-code', self.pc_pair)
        app.router.add_post('/_t3/launch', self.t3_launch)

    async def close(self):
        for front, back in tuple(self.sockets):
            await front.close(); await back.close()
        for client in self.clients.values():
            await client.close()
