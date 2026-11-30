"""Per-MCP-process control proof. Never exposed in tool arguments or results."""
import secrets
import threading

import device_routing as routing

_lock = threading.RLock()
_proofs = {}


def _key():
    row = routing.current()
    return routing.session_id(), row['device_id']


def proof():
    key = _key()
    with _lock:
        # Transport epochs change on a transient reconnect. Authorization belongs
        # to this in-memory conversation/device proof, not that transport.
        if key not in _proofs:
            _proofs[key] = secrets.token_urlsafe(32)
        return _proofs[key]


def forget():
    with _lock:
        _proofs.pop(_key(), None)
