"""Universal command-line fallback for any Orca agent/Bot. JSON input via stdin."""
import asyncio,base64,json,os,re,sys,uuid
from pathlib import Path

async def main():
    args=sys.argv[1:]
    has_session=False
    if args==['--new-session']:
        print(uuid.uuid4().hex);return
    if args[:1]==['--session']:
        if len(args)<3 or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,80}',args[1]):
            raise SystemExit('Expected --session SESSION_ID TOOL; use --new-session to create an ID.')
        os.environ['ORCA_LOCAL_SESSION']=args[1];has_session=True;args=args[2:]
    if not args or args[0] in ('--help','help'):
        print('Use local-pc --tools for the current catalog. Use --session ID --interactive '
              'for a conversation. Each input line has id, tool, arguments. One registered PC is '
              'selected as needed; with several, choose once using pc_connect. Authorization '
              'proof remains in the running process.');return
    if args[0] not in ('--tools','pc_list_devices','list_devices') and not has_session:
        raise SystemExit('Use --session ID TOOL or --session ID --interactive; generate an ID with --new-session.')
    import local_mcp
    async def call(name, arguments):
        if name.startswith('pc_'):
            return await local_mcp.mcp.call_tool(name, arguments)
        # Explicit names from existing CLI scripts are supported on demand. MCP discovery uses only the new catalog.
        import pc_compat
        return await pc_compat.mcp.call_tool(name, arguments)
    if args[0]=='--tools':
        print(json.dumps([t.model_dump(mode='json') for t in await local_mcp.mcp.list_tools()],ensure_ascii=False));return
    if args[0]=='--interactive':
        for line in sys.stdin:
            request_id=None
            try:
                request=json.loads(line);request_id=request.get('id')
                result=await call(request['tool'],request.get('arguments',{}))
                print(json.dumps({'id':request_id,'result':serialize(result)},ensure_ascii=False),flush=True)
            except Exception:
                print(json.dumps({'id':request_id,'error':'Tool call failed; inspect the connection before repeating a request'}),flush=True)
        return
    data=(sys.stdin.read() if len(args)>1 and args[1]=='--stdin' else args[1] if len(args)>1 else '{}')
    result=await call(args[0],json.loads(data))
    print(json.dumps(serialize(result),ensure_ascii=False))


def serialize(result):
    blocks=result[0] if isinstance(result,tuple) else result
    output=[]
    for item in blocks:
        value=item.model_dump(mode='json') if hasattr(item,'model_dump') else item
        if isinstance(value,dict) and value.get('type')=='image':
            folder=Path('/var/lib/orca/local-pc/images');folder.mkdir(mode=0o700,exist_ok=True)
            suffix='.jpg' if value.get('mimeType')=='image/jpeg' else '.png'
            dest=folder/(uuid.uuid4().hex+suffix);dest.write_bytes(base64.b64decode(value['data']));dest.chmod(0o600)
            value={'type':'image','path':str(dest),'note':'Use your image viewing tool on this cloud-local path.'}
        output.append(value)
    return output

if __name__=='__main__':asyncio.run(main())
