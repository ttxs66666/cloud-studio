"""RFC 6238 SHA-1 TOTP and DPAPI-protected, atomic replay/throttle state."""
import base64
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import struct
import threading
import time
from urllib.parse import quote, urlencode
import uuid


def totp(secret, counter, digits=6):
    if digits not in (6, 8) or not 0 <= counter < 2**64:
        raise ValueError('Invalid TOTP parameters')
    digest = hmac.new(secret, struct.pack('>Q', counter), hashlib.sha1).digest()
    offset = digest[-1] & 15
    value = struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7fffffff
    return str(value % (10**digits)).zfill(digits)


class TotpStore:
    # A code remains eligible through three periods after the authenticator
    # replaces it (90 seconds). Keep the existing one-period clock-skew allowance.
    LOOKBACK_STEPS = 3
    FUTURE_STEPS = 1

    def __init__(self, path, protect, unprotect, clock=time.time):
        self.path = Path(path)
        self.protect, self.unprotect, self.clock = protect, unprotect, clock
        self.lock = threading.RLock()
        self.data = {'version': 1, 'secret': '', 'configured': False,
                     'last_counter': -1, 'failures': 0, 'locked_until': 0, 'wall': 0}
        if self.path.exists():
            stored = json.loads(self.unprotect(self.path.read_bytes()))
            if (not isinstance(stored, dict) or set(stored) != set(self.data)
                    or stored['version'] != 1 or type(stored['configured']) is not bool
                    or not isinstance(stored['secret'], str)
                    or len(base64.b32decode(stored['secret'], casefold=False)) != 20
                    or any(type(stored[k]) is not int for k in ('last_counter', 'failures', 'locked_until', 'wall'))
                    or stored['last_counter'] < -1 or not 0 <= stored['failures'] <= 5
                    or min(stored['locked_until'], stored['wall']) < 0):
                raise ValueError('验证器记录无法读取，请在原来的 Windows 账号使用。')
            self.data = stored

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            protected = self.protect(json.dumps(self.data).encode('utf-8'))
            with temp.open('xb') as output:
                output.write(protected)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)

    def _now(self):
        return max(int(self.clock()), self.data['wall'])

    @property
    def configured(self):
        with self.lock:
            return self.data['configured']

    @property
    def locked(self):
        with self.lock:
            return self._now() < self.data['locked_until']

    def setup(self, device_name, installation_id):
        with self.lock:
            if self.configured:
                raise ValueError('验证器已经绑定，无需再次添加。')
            if not self.data['secret']:
                self.data['secret'] = base64.b32encode(secrets.token_bytes(20)).decode('ascii')
            self._save()
            label = str(device_name) + '-' + str(installation_id)[:8]
            uri = 'otpauth://totp/' + quote('Orca PC', safe='') + ':' + quote(label, safe='') + '?' + urlencode({
                'secret': self.data['secret'], 'issuer': 'Orca PC', 'algorithm': 'SHA1', 'digits': 6, 'period': 30})
            import qrcode
            output = io.BytesIO()
            qrcode.make(uri).save(output, format='PNG')
            return {'qr_png': base64.b64encode(output.getvalue()).decode('ascii'), 'label': label,
                    'manual_key': self.data['secret'], 'issuer': 'Orca PC',
                    'algorithm': 'SHA1', 'digits': 6, 'period': 30}

    def verify(self, code, *, confirm=False, eligible=True):
        with self.lock:
            if not self.data['secret'] or self.configured == confirm:
                return False
            now = self._now()
            if now < self.data['locked_until']:
                return False
            if self.data['locked_until']:
                self.data['failures'] = 0
                self.data['locked_until'] = 0
            self.data['wall'] = now
            valid = None
            if eligible and isinstance(code, str) and re.fullmatch('[0-9]{6}', code):
                secret = base64.b32decode(self.data['secret'])
                for counter in range(max(0, now // 30 - self.LOOKBACK_STEPS),
                                     now // 30 + self.FUTURE_STEPS + 1):
                    if hmac.compare_digest(totp(secret, counter), code) and counter > self.data['last_counter']:
                        valid = max(counter, valid if valid is not None else -1)
            if valid is None:
                self.data['failures'] += 1
                if self.data['failures'] >= 5:
                    self.data['locked_until'] = now + 300
            else:
                self.data['last_counter'] = valid
                self.data['failures'] = 0
                if confirm:
                    self.data['configured'] = True
            self._save()
            return valid is not None
