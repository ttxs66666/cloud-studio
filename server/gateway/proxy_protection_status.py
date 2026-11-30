"""Optional read-only component readiness, explicitly not proof of full egress health."""
import json
import os
import subprocess
import threading
import time


class ProxyProtectionMonitor:
    INTERVAL_SEC = 10
    STALE_SEC = 30

    def __init__(self, *, enabled=False, check_script=None, run=None, monotonic=None, wall_time=None):
        self.enabled = enabled
        self._check_script = check_script or '/opt/cloud-studio/egress/check_ready.py'
        self._run_command = run or subprocess.run
        self._monotonic = monotonic or time.monotonic
        self._wall_time = wall_time or time.time
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._checked_mono = None
        self._value = self._result(None, 0)

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        raw = env.get('CLOUD_STUDIO_STATUS_PROXY_ENABLED') or env.get('ORCA_STATUS_PROXY_ENABLED', '')
        script = env.get('CLOUD_STUDIO_PROXY_CHECK_SCRIPT') or '/opt/cloud-studio/egress/check_ready.py'
        return cls(enabled=raw.lower() in ('1', 'true', 'yes'), check_script=script)

    @staticmethod
    def _result(ready, checked_at):
        return {'enabled': True, 'checkedAt': checked_at,
                'state': 'local_ready' if ready is True else 'degraded' if ready is False else 'unknown',
                'componentsReady': ready, 'egressReachable': None, 'kernelProtectionVerified': None}

    def snapshot(self):
        if not self.enabled: return None
        with self._lock:
            value = dict(self._value)
            checked = self._checked_mono
        if checked is None or self._monotonic() - checked > self.STALE_SEC:
            return self._result(None, value['checkedAt'])
        return value

    def _check_once(self):
        ready = None
        try:
            result = self._run_command(['/usr/bin/python3', '-I', self._check_script, '--wait', '0'],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=6)
            if len(result.stdout) <= 65536:
                value = json.loads(result.stdout)
                if (value.get('read_only') is True and value.get('scope') == 'local_boot_services_and_owned_listeners'
                    and value.get('upstream_connectivity_tested') is False and type(value.get('ready')) is bool
                    and result.returncode == (0 if value['ready'] else 1)):
                    ready = value['ready']
        except Exception:
            pass
        with self._lock:
            self._value = self._result(ready, int(self._wall_time()*1000))
            self._checked_mono = self._monotonic()

    def _loop(self):
        while not self._stop.is_set():
            started = self._monotonic()
            self._check_once()
            if self._stop.wait(max(0, self.INTERVAL_SEC-(self._monotonic()-started))): break

    def start(self):
        if self.enabled and (self._thread is None or not self._thread.is_alive()):
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name='proxy-readiness', daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=7)
