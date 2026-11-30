"""Local-only adapter from the account gateway to official T3 pairing CLI."""
from __future__ import annotations
import argparse
import asyncio
import base64
from datetime import datetime, timezone
import hmac
import ipaddress
import json
import logging
from pathlib import Path
import re
import struct
from urllib.parse import urlsplit
import uuid
import zlib
import qrcode
from aiohttp import web

# Official v0.1.11 packages/contracts/src/auth.ts: PAIRING_CODE_ALPHABET/LENGTH.
PAIRING_FRAGMENT = re.compile(r'token=[23456789ABCDEFGHJKLMNPQRSTUVWXYZ]{12}')


def qr_png(payload):
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=4)
    qr.add_data(payload); qr.make(fit=True)
    matrix = qr.get_matrix(); scale = max(2, min(6, 640//len(matrix)))
    width = len(matrix)*scale
    rows = bytearray()
    for row in matrix:
        pixels = b''.join((b'\x00' if value else b'\xff')*scale for value in row)
        for _ in range(scale): rows.extend(b'\x00'+pixels)
    def chunk(kind,data):
        return struct.pack('>I',len(data))+kind+data+struct.pack('>I',zlib.crc32(kind+data)&0xffffffff)
    png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',width,width,8,0,0,0,0))+chunk(b'IDAT',zlib.compress(rows,9))+chunk(b'IEND',b'')
    return base64.b64encode(png).decode('ascii')


def normalize_result(result, origin):
    url = result.get('pairUrl','')
    if not isinstance(url, str) or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url):
        raise ValueError('Invalid official pairing response')
    parsed, trusted = urlsplit(url), urlsplit(origin)
    if (parsed.scheme != 'https' or parsed.netloc != trusted.netloc or parsed.path != '/pair' or parsed.query or
            not PAIRING_FRAGMENT.fullmatch(parsed.fragment)):
        raise ValueError('Invalid official pairing response')
    expiry = result.get('expiresAt')
    if isinstance(expiry,(int,float)):
        expiry = datetime.fromtimestamp(expiry/1000 if expiry>100000000000 else expiry,timezone.utc)
    else:
        expiry = datetime.fromisoformat(str(expiry).replace('Z','+00:00'))
    if expiry.tzinfo is None or not 0 < (expiry-datetime.now(timezone.utc)).total_seconds() <= 360:
        raise ValueError('Invalid pairing expiry')
    return dict(ok=True,url=origin+'/_t3/pair#'+parsed.fragment,pairingUrl=url,
                expiresAt=expiry.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00','Z'),qrPngBase64=qr_png(url))


async def create_pair(config, scope, installation):
    command = [config['cli'], 'auth', 'pairing', 'create', '--base-dir', config['baseDir'], '--base-url', config['origin']+'/',
               '--ttl', '5m', '--label', 'CloudStudio '+scope+' '+installation[:8], '--json']
    process = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(process.communicate(), 25)
    except asyncio.TimeoutError:
        process.kill(); await process.wait()
        raise ValueError('Pairing unavailable') from None
    if process.returncode != 0 or len(out) > 65536:
        raise ValueError('Pairing unavailable')
    return normalize_result(json.loads(out), config['origin'])


def create_app(config, pair=create_pair):
    app = web.Application(client_max_size=8192)
    slots = asyncio.Semaphore(2)
    async def launch(request):
        try:
            if not ipaddress.ip_address(request.remote).is_loopback:
                return web.json_response({'ok':False},status=403)
            values = request.headers.getall('Authorization',[])
            if len(values)!=1 or not hmac.compare_digest(values[0], 'Bearer '+config['key']):
                return web.json_response({'ok':False},status=403)
            data = await request.json()
            if set(data)!={'scope','installationId'} or data['scope'] not in ('runtime','mobile'):
                raise ValueError()
            installation = str(uuid.UUID(data['installationId']))
            async with slots:
                result = await pair(config,data['scope'],installation)
            return web.json_response(result, headers={'Cache-Control':'no-store','Referrer-Policy':'no-referrer'})
        except Exception:
            return web.json_response({'ok':False,'error':'pairing_unavailable'},status=503)
    app.router.add_post('/launch', launch)
    return app


def main():
    parser=argparse.ArgumentParser(); parser.add_argument('--config',required=True); args=parser.parse_args()
    config=json.loads(Path(args.config).read_text())
    for logger in ('aiohttp.access','aiohttp.server','aiohttp.client','asyncio'):
        logging.getLogger(logger).disabled=True
    web.run_app(
        create_app(config),
        host=config.get('listenHost', '127.0.0.1'),
        port=int(config.get('listenPort', 18472)),
        access_log=None,
        print=None,
    )


if __name__=='__main__': main()
