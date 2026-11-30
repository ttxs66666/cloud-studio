"""Low-overhead, aggregate-only Linux status cache (standard library only)."""

from collections import deque
from decimal import Decimal, DecimalException
from pathlib import Path
import math
import os
import threading
import time


def _read_text(path):
    return Path(path).read_text(encoding="ascii")


def _capacity(env, name):
    value = env.get(name)
    if value is None:
        return None
    try:
        mbps = Decimal(str(value))
        if not mbps.is_finite() or mbps <= 0:
            return None
        bits = mbps * 1_000_000
        # JSON consumers use finite IEEE-754 numbers. Avoid exporting infinity.
        if not math.isfinite(float(bits)) or float(bits) <= 0:
            return None
        return int(bits) if bits == bits.to_integral_value() else float(bits)
    except (DecimalException, ValueError, OverflowError):
        return None


def _eligible_interface(name):
    return bool(name) and name != "lo" and not name.startswith(("docker", "veth", "br-"))


def _default_interfaces(ipv4, ipv6=""):
    """Prefer lowest-metric UP IPv4 defaults; fall back to IPv6 defaults."""
    candidates = []
    for line in ipv4.splitlines():
        fields = line.split()
        if len(fields) < 8:
            continue
        try:
            iface, destination, flags, metric, mask = (
                fields[0], int(fields[1], 16), int(fields[3], 16),
                int(fields[6]), int(fields[7], 16),
            )
        except ValueError:
            continue
        if destination == mask == 0 and flags & 1 and metric >= 0 and _eligible_interface(iface):
            candidates.append((metric, iface))
    if not candidates:
        for line in ipv6.splitlines():
            fields = line.split()
            if len(fields) < 10:
                continue
            try:
                destination, prefix, metric, flags = (
                    int(fields[0], 16), int(fields[1], 16),
                    int(fields[5], 16), int(fields[8], 16),
                )
            except ValueError:
                continue
            iface = fields[9]
            if destination == prefix == 0 and flags & 1 and _eligible_interface(iface):
                candidates.append((metric, iface))
    if not candidates:
        return ()
    lowest = min(metric for metric, _ in candidates)
    return tuple(sorted({iface for metric, iface in candidates if metric == lowest}))


def _cpu(text):
    lines = text.splitlines()
    aggregate = next(line.split() for line in lines if line.startswith("cpu "))
    values = [int(item) for item in aggregate[1:9]]
    if len(values) < 4 or any(value < 0 for value in values):
        raise ValueError("invalid counters")
    # guest/guest_nice are already included in user/nice; only sum first 8.
    total = sum(values)
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    cores = sum(1 for line in lines if line.split() and line.split()[0][3:].isdigit()
                and line.split()[0].startswith("cpu"))
    return total, idle, max(1, cores)


def _memory(text):
    values = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            values[parts[0].rstrip(":")] = max(0, int(parts[1])) * 1024
    total = values["MemTotal"]
    available = min(total, values["MemAvailable"])
    swap_total = values.get("SwapTotal", 0)
    return {
        "totalBytes": total,
        "usedBytes": total - available,
        "availableBytes": available,
        "cachedBytes": min(available, sum(values.get(key, 0) for key in
                                         ("Cached", "Buffers", "SReclaimable"))),
        "swapTotalBytes": swap_total,
        "swapUsedBytes": max(0, swap_total - values.get("SwapFree", 0)),
    }


def _network(text, interfaces):
    counters = {}
    for line in text.splitlines():
        name, sep, payload = line.partition(":")
        name = name.strip()
        if sep and name in interfaces:
            fields = payload.split()
            if len(fields) < 16:
                raise ValueError("invalid counters")
            rx, tx = int(fields[0]), int(fields[8])
            if rx < 0 or tx < 0:
                raise ValueError("invalid counters")
            counters[name] = (rx, tx)
    if set(counters) != set(interfaces):
        raise ValueError("missing counters")
    return counters


class ServerStatusSampler:
    """One daemon samples every two seconds; HTTP requests only copy its cache.

    Readers and clocks are injectable for deterministic, platform-neutral tests.
    ``snapshot`` returns None until two successful readings form an interval.
    Collection failures preserve the last valid cache and are retried next tick.
    """

    INTERVAL_SEC = 2
    HISTORY_SIZE = 180

    def __init__(self, *, read_text=None, statvfs=None, monotonic=None,
                 wall_time=None, tx_capacity=None, rx_capacity=None):
        self._read_text = read_text or _read_text
        # Resolve lazily so importing/fixture testing also works on Windows.
        self._statvfs = statvfs or getattr(os, "statvfs", None)
        self._monotonic = monotonic or time.monotonic
        self._wall_time = wall_time or time.time
        self._tx_capacity = tx_capacity
        self._rx_capacity = rx_capacity
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        self.ready_event = threading.Event()
        self._thread = None
        self._previous = None
        self._latest = None
        self._points = deque(maxlen=self.HISTORY_SIZE)

    @classmethod
    def from_env(cls, env=None, **kwargs):
        env = os.environ if env is None else env
        tx = _capacity(env, "CLOUD_STUDIO_STATUS_TX_CAP_MBPS") or _capacity(env, "ORCA_STATUS_TX_CAP_MBPS")
        rx = _capacity(env, "CLOUD_STUDIO_STATUS_RX_CAP_MBPS") or _capacity(env, "ORCA_STATUS_RX_CAP_MBPS")
        return cls(tx_capacity=tx, rx_capacity=rx, **kwargs)

    def start(self):
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._previous = None
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run, name="server-status", daemon=True)
            self._thread.start()

    def stop(self):
        with self._lifecycle_lock:
            self._stop_event.set()
            thread = self._thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=5)

    def snapshot(self, *, history_full=False, since=None):
        with self._lock:
            if self._latest is None:
                return None
            result = {key: dict(value) if isinstance(value, dict) else value
                      for key, value in self._latest.items()}
            if history_full or since is not None:
                result["history"] = {
                    "intervalSec": self.INTERVAL_SEC,
                    "points": [list(point) for point in self._points
                               if history_full or point[0] > since],
                }
            return result

    def _optional_text(self, path):
        try:
            return self._read_text(path)
        except OSError:
            return ""

    def _collect(self):
        cpu = _cpu(self._read_text("/proc/stat"))
        memory = _memory(self._read_text("/proc/meminfo"))
        loads = [float(value) for value in self._read_text("/proc/loadavg").split()[:3]]
        uptime = float(self._read_text("/proc/uptime").split()[0])
        if len(loads) != 3 or not all(math.isfinite(value) and value >= 0 for value in loads + [uptime]):
            raise ValueError("invalid numeric data")
        route = self._optional_text("/proc/net/route")
        interfaces = _default_interfaces(route)
        if not interfaces:
            interfaces = _default_interfaces(route, self._optional_text("/proc/net/ipv6_route"))
        counters = _network(self._read_text("/proc/net/dev"), interfaces)
        # The account service intentionally masks /var/lib/orca. statvfs on
        # that inaccessible mount can succeed but report its tiny tmpfs, not
        # the workbench volume. Both real data and / share the root partition;
        # use the contract's root fallback without weakening service isolation.
        disk = self._statvfs("/")
        fragment = disk.f_frsize or disk.f_bsize
        disk_data = {"totalBytes": disk.f_blocks * fragment,
                     "usedBytes": max(0, disk.f_blocks - disk.f_bfree) * fragment}
        return cpu, memory, loads, uptime, counters, disk_data

    def _sample(self):
        # No cache lock is held during any file/system IO.
        cpu, memory, loads, uptime, counters, disk = self._collect()
        now = self._monotonic()
        sampled_at = int(self._wall_time() * 1000)
        previous = self._previous
        self._previous = (now, cpu, counters)
        if previous is None:
            return False
        elapsed = now - previous[0]
        if not math.isfinite(elapsed) or elapsed <= 0:
            return False
        total_delta = cpu[0] - previous[1][0]
        idle_delta = cpu[1] - previous[1][1]
        percent = (100 * (total_delta - idle_delta) / total_delta
                   if total_delta > 0 and 0 <= idle_delta <= total_delta else 0.0)
        rx = tx = 0
        # Changed routing or a reset starts a fresh rate interval, never a spike.
        if counters.keys() == previous[2].keys():
            for iface, (current_rx, current_tx) in counters.items():
                old_rx, old_tx = previous[2][iface]
                rx += max(0, current_rx - old_rx)
                tx += max(0, current_tx - old_tx)
        network = {"rxBytesPerSec": rx / elapsed, "txBytesPerSec": tx / elapsed}
        if self._tx_capacity is not None:
            network["txCapacityBitsPerSec"] = self._tx_capacity
        if self._rx_capacity is not None:
            network["rxCapacityBitsPerSec"] = self._rx_capacity
        latest = {
            "ok": True, "sampledAt": sampled_at,
            "host": {"uptimeSec": uptime},
            "cpu": dict(zip(("percent", "cores", "load1", "load5", "load15"),
                            (percent, cpu[2], *loads))),
            "memory": memory, "disk": disk, "network": network,
        }
        point = (sampled_at, percent, memory["usedBytes"], rx / elapsed, tx / elapsed)
        with self._lock:
            # Keep incremental history strictly ascending if wall time steps back.
            # The real sample timestamp is retained; no fabricated request time.
            if self._points and sampled_at <= self._points[-1][0]:
                self._points.clear()
            self._latest = latest
            self._points.append(point)
            self.ready_event.set()
        return True

    def _run(self):
        while not self._stop_event.is_set():
            started = self._monotonic()
            try:
                self._sample()
            except Exception:
                # Do not disclose proc contents, paths, or exceptions via the API.
                pass
            delay = max(0, self.INTERVAL_SEC - (self._monotonic() - started))
            if self._stop_event.wait(delay):
                break
