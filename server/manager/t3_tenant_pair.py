"""Serve the vetted official T3 pairing adapter within one tenant namespace."""
from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
from pathlib import Path
import re
import uuid

from aiohttp import web

from t3_pair_helper import create_app, normalize_result


# Both official workbench primary browser pairing and T3 Mobile inherit the
# grant's scopes. T3 0.1.11 authorizes plain projects and chat under these two
# scopes. Provider setup stays with the operator in the tenant namespace.
PAIRING_SCOPES = ('orchestration:read', 'orchestration:operate')


def _authorized(request, config):
    values = request.headers.getall('Authorization', [])
    return (request.remote == '127.0.0.1' and len(values) == 1 and values[0].isascii()
            and hmac.compare_digest(values[0], 'Bearer ' + config['key']))


async def _cli(config, *args):
    process = await asyncio.create_subprocess_exec(
        config['cli'], 'auth', 'pairing', *args, '--base-dir', config['baseDir'],
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), 15)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode or len(stdout) > 65536:
        raise ValueError('Official pairing CLI failed')
    return stdout


async def _issue(config, label, ttl):
    scope_flags = [part for scope in PAIRING_SCOPES for part in ('--scope', scope)]
    raw = await _cli(config, 'create', '--base-url', config['origin'] + '/', '--ttl', ttl,
                     '--label', label, *scope_flags, '--json')
    result = json.loads(raw)
    granted = result.get('scopes')
    if not isinstance(granted, list) or len(granted) != len(PAIRING_SCOPES) or set(granted) != set(PAIRING_SCOPES):
        raise ValueError('Unexpected official pairing scopes')
    return result


async def _tenant_pair(config, scope, installation):
    return normalize_result(await _issue(config, 'Workbench ' + scope + ' ' + installation[:8], '5m'),
                            config['origin'])


async def _probe(config):
    """Issue a short-lived private grant, verify it and revoke it without returning a code."""
    label = 'Workbench isolated probe ' + uuid.uuid4().hex

    async def matching_grants():
        rows = json.loads(await _cli(config, 'list', '--json'))
        if not isinstance(rows, list):
            raise ValueError('Official pairing list failed')
        return [row['id'] for row in rows if row.get('label') == label]

    issued = None
    try:
        result = await _issue(config, label, '30s')
        issued = result['id']
        normalize_result(result, config['origin'])
    finally:
        # Include the announced ID in case a stalled list races with expiry. A
        # timed-out command can still have committed a grant identified by label.
        grants = await matching_grants()
        if issued is not None and issued not in grants:
            grants.append(issued)
        for grant in grants:
            if not isinstance(grant, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', grant):
                raise ValueError('Unexpected official pairing ID')
            await _cli(config, 'revoke', grant)
        if await matching_grants():
            raise ValueError('Official pairing probe cleanup failed')


def tenant_app(config):
    app = create_app(config, pair=_tenant_pair)
    lock = asyncio.Lock()

    async def probe(request):
        if not _authorized(request, config):
            return web.json_response({'ok': False}, status=403)
        if request.can_read_body or lock.locked():
            return web.json_response({'ok': False}, status=409)
        async with lock:
            try:
                await _probe(config)
            except (OSError, ValueError, TypeError, KeyError, TimeoutError):
                return web.json_response({'ok': False}, status=503)
        return web.json_response({'ok': True}, headers={'Cache-Control': 'no-store'})

    app.router.add_post('/_internal/probe', probe)
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding='utf-8'))
    for logger in ('aiohttp.access', 'aiohttp.server', 'aiohttp.client', 'asyncio'):
        logging.getLogger(logger).disabled = True
    web.run_app(tenant_app(config), host='127.0.0.1', port=18338, access_log=None, print=None)


if __name__ == '__main__':
    main()
