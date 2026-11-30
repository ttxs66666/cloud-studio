"""One physical desktop lease across independent local-tool workers.

Each channel keeps its own helper and snapshots. The arbiter never transfers a
helper, grant or snapshot; switching owners invalidates a helper's old view.
"""
import threading
import time


class DesktopArbiter:
    def __init__(self, clock=time.monotonic, lease_seconds=60):
        self.clock, self.lease_seconds = clock, lease_seconds
        self.guard = threading.RLock()
        self.execution = threading.Lock()
        self.owner = None
        self.expires = 0
        self.version = 0

    def _expire(self):
        if self.owner is not None and self.clock() >= self.expires:
            self.owner = None
            self.version += 1

    def claim(self, channel, grant):
        with self.guard:
            self._expire()
            owner = (channel, grant)
            if self.owner not in (None, owner):
                return None
            if self.owner != owner:
                self.owner = owner
                self.version += 1
            self.expires = self.clock() + self.lease_seconds
            return self.version

    def release(self, channel, grant=None):
        with self.guard:
            self._expire()
            if self.owner is not None and self.owner[0] == channel and (grant is None or self.owner[1] == grant):
                self.owner = None
                self.expires = 0
                self.version += 1
                return True
            return False

    def status(self):
        with self.guard:
            self._expire()
            return {'desktop_busy_channel': self.owner[0] if self.owner else None}


class ChannelDesktop:
    """Interrupt only our helper, and never preempt another channel's lease."""
    def __init__(self, runtime, arbiter, channel):
        self.runtime, self.arbiter, self.channel = runtime, arbiter, channel
        self.guard = threading.RLock()
        self.generation = 0
        self.seen_version = None

    @staticmethod
    def _error(code, message):
        return {'ok': False, 'error_code': code, 'error': message, 'execution_state': 'not_started'}

    @property
    def enabled(self):
        return self.runtime.enabled

    def set_enabled(self, enabled):
        if enabled is False:
            with self.guard:
                self.generation += 1
            try:
                return self.runtime.set_enabled(enabled)
            finally:
                self.arbiter.release(self.channel)
        return self.runtime.set_enabled(enabled)

    def revoke(self):
        with self.guard:
            self.generation += 1
        try:
            self.runtime.revoke()
        finally:
            self.arbiter.release(self.channel)

    def close(self):
        with self.guard:
            self.generation += 1
        try:
            self.runtime.close()
        finally:
            self.arbiter.release(self.channel)

    def release(self, session_id):
        try:
            return self.runtime.release(session_id)
        finally:
            self.arbiter.release(self.channel, session_id)

    def call(self, operation, session_id, authorization=None):
        with self.guard:
            generation = self.generation
        if not self.arbiter.execution.acquire(blocking=False):
            return self._error('busy', '另一工作台正在使用桌面，请稍后重试。')
        try:
            with self.guard:
                if generation != self.generation or not self.runtime.enabled:
                    return self._error('disabled', '此工作台的桌面操作已停止。')
            if authorization is not None:
                authorization()
            version = self.arbiter.claim(self.channel, session_id)
            if version is None:
                return self._error('busy', '另一工作台或会话正在使用桌面，请先结束其桌面操作。')
            with self.guard:
                if generation != self.generation:
                    return self._error('disabled', '此工作台的桌面操作已停止。')
                # A different channel may have changed the desktop since this
                # helper's last observation. Never let an old snapshot act.
                if self.seen_version != version:
                    self.runtime.revoke()
                    self.seen_version = version
            result = self.runtime.call(operation, session_id, authorization=authorization)
            with self.guard:
                if generation == self.generation:
                    self.arbiter.claim(self.channel, session_id)
            return result
        finally:
            self.arbiter.execution.release()
