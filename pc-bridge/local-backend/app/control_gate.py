"""Memory-only control grants; transport generations fence requests, not grants."""
import hashlib
import hmac
import re
import uuid


class ControlGate:
    # Access only while the owning worker's lock is held.
    MODES = ('totp', 'hybrid', 'off')

    def __init__(self, error_type, store, mode='totp'):
        if mode not in self.MODES:
            raise ValueError('请选择有效的身份验证方式。')
        self.error_type, self.store = error_type, store
        self.mode = mode
        self.local_access = False
        self.paused = False
        self.generation = 0
        self.connection_id = None
        self.grant = None
        self.agent = ''
        self.source = ''
        self.open_grants = {}

    def reset(self, connection_id=None):
        self.generation += 1
        self.connection_id = connection_id
        self.grant = None
        self.agent = ''
        self.source = ''
        self.open_grants.clear()
        self.local_access = False
        # Ending an unverified session must not silently grant access again.
        self.paused = self.mode == 'off'

    def transport(self, connection_id=None):
        if self.connection_id != connection_id:
            self.generation += 1
            self.connection_id = connection_id

    def set_local_access(self, enabled):
        if self.mode == 'totp':
            raise ValueError('请先选择“验证器加本机快捷授权”。')
        self.local_access = enabled and self.mode == 'hybrid'
        self.paused = not enabled if self.mode == 'off' else False

    def status(self):
        return {'totp_configured': bool(self.store and self.store.configured),
                'control_state': self.state, 'control_agent': self.agent,
                'auth_mode': self.mode, 'authentication_enabled': self.mode != 'off',
                'local_access_enabled': self.local_access,
                'control_paused': self.paused, 'authorization_source': self.source}

    @property
    def state(self):
        if self.grant or self.open_grants:
            return 'authorized' if self.connection_id else 'disconnected'
        if self.paused:
            return 'waiting' if self.connection_id else 'disconnected'
        if self.mode == 'off' or (self.mode == 'hybrid' and self.local_access):
            return 'waiting' if self.connection_id else 'disconnected'
        if not self.store or not self.store.configured:
            return 'unconfigured'
        if self.store.locked:
            return 'locked'
        if not self.connection_id:
            return 'disconnected'
        return 'waiting'

    @staticmethod
    def identity(session, proof):
        if (not isinstance(session, str) or not session or len(session) > 256
                or not isinstance(proof, str) or not re.fullmatch(r'[A-Za-z0-9_-]{32,256}', proof)):
            return None
        return (session, hashlib.sha256(proof.encode('ascii')).digest())

    def current(self, connection_id, generation):
        return (bool(self.connection_id) and connection_id == self.connection_id
                and generation == self.generation)

    def pair(self, code, identity, connection_id, generation, agent):
        if (not self.current(connection_id, generation) or self.grant
                or self.mode == 'off' or not self.store or not self.store.configured):
            raise self.error_type('Local authenticator authorization unavailable', 403)
        if not self.store.verify(code, eligible=identity is not None):
            raise self.error_type('Invalid or replayed authenticator code, or temporarily locked', 403)
        self.grant = (identity, generation, uuid.uuid4().hex)
        self.agent = agent
        self.source = 'totp'
        return {'authorized': True, 'control_state': self.state}

    def require(self, identity, connection_id, generation, *, claim=False, agent='Cloud agent'):
        if not self.current(connection_id, generation) or identity is None:
            raise self.error_type('Local control connection is unavailable or changed', 403)
        if self.mode == 'off' and not self.paused:
            if identity not in self.open_grants and claim:
                if len(self.open_grants) >= 128:
                    raise self.error_type('Local controller limit reached; end control on the PC', 429)
                self.open_grants[identity] = uuid.uuid4().hex
                self.agent, self.source = agent, 'off'
            if identity in self.open_grants:
                return self.open_grants[identity]
        if not self.grant and self.mode == 'hybrid' and self.local_access and claim:
            self.grant = (identity, generation, uuid.uuid4().hex)
            self.agent, self.source = agent, 'local'
        if (self.grant is None
                or identity[0] != self.grant[0][0]
                or not hmac.compare_digest(identity[1], self.grant[0][1])):
            raise self.error_type('Local authenticator authorization required', 403)
        return self.grant[2]
