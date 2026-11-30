"""Aggregate-only cached status under the existing account access identity."""
import re
from aiohttp import web


class ServerStatusRoutes:
    def __init__(self, gateway, sampler, reject, proxy_monitor=None):
        self.gateway, self.sampler, self.reject = gateway, sampler, reject
        self.proxy_monitor = proxy_monitor

    async def get(self, request):
        # Keep the existing peer/origin boundary. Only this endpoint maps
        # missing/invalid/expired access credentials to the contract's 401.
        self.gateway.peer(request)
        try:
            credential = self.gateway.dual.bearer(request)
            _, row = self.gateway.resolve_credential(request, credential)
            if row is None:
                raise self.reject()
        except self.reject:
            raise self.reject(401, 'invalid_credentials') from None

        query = list(request.query.items())
        history_full, since = False, None
        if query:
            if query == [('history', 'full')]:
                history_full = True
            elif len(query) == 1 and query[0][0] == 'since' and re.fullmatch(r'-?[0-9]{1,19}', query[0][1]):
                since = int(query[0][1])
                if not -(2**63) <= since < 2**63:
                    raise self.reject(400, 'invalid_request')
            else:
                raise self.reject(400, 'invalid_request')

        # No shared proxy transaction lock, sampling, file IO, upstream calls,
        # binding mutations, or per-account data in this request path.
        result = self.sampler.snapshot(history_full=history_full, since=since)
        if result is None:
            raise self.reject(503, 'status_warming_up')
        proxy = self.proxy_monitor.snapshot() if self.proxy_monitor else None
        if proxy is not None:
            result['proxyProtection'] = proxy
        return web.json_response(result)

    def add_routes(self, app):
        app.router.add_get('/_access/server-status', self.get, allow_head=False)
