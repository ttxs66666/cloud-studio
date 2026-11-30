"""Cloud MCP facade for the user's Windows computer. No credentials in tool output."""
import hashlib, json, os, uuid
from pathlib import Path

def agent_label():
    label=os.environ.get('ORCA_LOCAL_AGENT')
    if not label:
        pid=os.getppid();label='Orca agent'
        for _ in range(7):
            try:
                args=Path(f'/proc/{pid}/cmdline').read_bytes().decode(errors='replace').lower()
                if any(s in args for s in ('agy_acp_server','localharness_external','/agy')):label='Antigravity';break
                if '/codex' in args:label='Codex';break
                stat=Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split();pid=int(stat[1])
                if pid<=1:break
            except (OSError,ValueError,IndexError):break
    parts=Path.cwd().parts
    if 'bots' in parts and parts.index('bots')+1<len(parts):label='Bot '+parts[parts.index('bots')+1]+' / '+label
    return label
project=Path.cwd().name or 'project'
project=''.join(c if c.isascii() and (c.isalnum() or c in '-_') else '_' for c in project)[:50]
context={'session':os.environ.get('ORCA_LOCAL_SESSION') or uuid.uuid4().hex[:12],
         'agent':agent_label(),
         'project':project+'-'+hashlib.sha256(str(Path.cwd()).encode()).hexdigest()[:8]}
os.environ['ORCA_LOCAL_CONTEXT']=json.dumps(context,ensure_ascii=True)
from pc_catalog import mcp

if __name__ == "__main__":
    mcp.run(transport="stdio")
