"""Compatibility entry points for explicitly named commands from earlier CLI scripts."""
import base64, json
import vps_mcp as bridge
from mcp.server.fastmcp import Image
mcp=bridge.legacy_server()

@mcp.tool()
def list_devices()->str:
    """List registered PCs by device_id, display_name, online and epoch. Never selects a PC."""
    return json.dumps(bridge.routing.list_devices(),ensure_ascii=False)

@mcp.tool()
def select_device(device_id:str)->str:
    """Explicitly select one online PC for this conversation, then call control_status.
    No default device or fallback. Same-endpoint reconnect refreshes on the next operation.
    Task references remain bound to their original conversation and PC.
    """
    return json.dumps(bridge.routing.select_device(device_id),ensure_ascii=False)


@mcp.tool()
def pair_control(code:str)->str:
    """Authorize this conversation with the user's current six-digit authenticator TOTP.
    User binds the authenticator once in the PC panel. Codes from the previous three 30-second periods are accepted if unused.
    Call control_status first: if unauthorized and auth_mode=off or local_access_enabled,
    call get_context to claim available local authorization; otherwise ask the user for TOTP.
    Never guess codes. Same-process transient reconnect preserves authorization; service stop,
    explicit revocation/end_pairing or a new MCP process requires fresh authorization when enabled.
    If the result is uncertain, use control_status rather than retrying a consumed code.
    """
    return bridge._proxy('pair_control', {'code':code})


@mcp.tool()
def control_status()->str:
    """Inspect authorization first after select_device or an uncertain pairing result.
    Returns auth_mode (totp/hybrid/off), local_access_enabled, authorization_source and
    control_paused. Inspection never claims or consumes pending local approval.
    If unauthorized and local/off access is allowed, use get_context to claim it;
    otherwise ask the user for TOTP. If control_paused, the user must enable locally
    or authorize with TOTP when enabled. Never returns codes or setup secrets.
    """
    return bridge._proxy('control_status', {})


@mcp.tool()
def end_pairing()->str:
    """End this PC control authorization and stop its owned local work. Keep the device and authenticator registered.
    Call ONLY after an explicit user request to end control or require re-verification.
    Never call automatically on task completion, errors, uncertainty, or a request you consider unusual.
    Turns off local quick permission and pauses control, including auth_mode=off.
    Resume requires the user's local enable action or unused TOTP when enabled.
    """
    result = bridge._rpc('end_pairing', {})
    bridge.control_auth.forget()
    return json.dumps(result,ensure_ascii=False)


@mcp.tool()
def get_context()->str:
    """Identify the LOCAL WINDOWS PC, session, project folder, directories and desktop availability.
    After select_device, inspect control_status first. This call claims available local/off
    authorization for this conversation; otherwise use pair_control with the user's TOTP.
    Includes selected device identity/epoch. Never retries a failed operation automatically.
    """
    return bridge._proxy('get_context',{})

@mcp.tool()
def read_file(path:str,offset:int=0,limit:int=200,encoding:str='utf-8')->str:
    """Read a local Windows text file with line numbers, paging and current SHA256. Relative paths use your project folder."""
    return bridge._proxy('read_file',locals())

@mcp.tool()
def write_file(path:str,content:str,expected_sha256:str|None=None)->str:
    """Create a UTF-8 local file atomically. Overwriting requires the SHA256 returned by a recent read; omitted hash means create-only."""
    return bridge._proxy('write_file',locals())

@mcp.tool()
def edit_file(path:str,old_text:str,new_text:str,expected_sha256:str,replace_all:bool=False)->str:
    """Precisely replace text in a local file after read. Ambiguous matches and stale content are rejected."""
    return bridge._proxy('edit_file',locals())

@mcp.tool()
def search_files(pattern:str,path:str|None=None,content:bool=False,max_results:int=100)->str:
    """Search local filenames (glob), or literal text with content=true. Bounded results; inspect truncated."""
    return bridge._proxy('search_files',locals())

@mcp.tool()
def list_directory(path:str|None=None,depth:int=1,max_entries:int=200)->str:
    """List a local Windows directory with bounded recursion. Omission uses this session's project folder."""
    return bridge._proxy('list_directory',locals())

@mcp.tool()
def make_directory(path:str)->str:
    """Create a local Windows folder and necessary parents."""
    return bridge._proxy('make_directory',locals())

@mcp.tool()
def move_file(source:str,destination:str)->str:
    """Move or rename a local Windows file or directory, refusing to overwrite an existing destination."""
    return bridge._proxy('move_file',locals())

@mcp.tool()
def read_image(path:str,max_size:int=1600):
    """View a local image. Returns actual image bytes to the model, not an inaccessible Windows path."""
    result=bridge._rpc('read_image',locals())
    return [json.dumps({k:v for k,v in result.items() if k!='base64'}),Image(data=base64.b64decode(result['base64']),format='png')]

@mcp.tool()
def start_process(program:str,args:list[str]|None=None,working_dir:str|None=None,env:dict[str,str]|None=None)->str:
    """Start an interactive local executable with literal argv and stdin. Return task_id; use write_stdin, read_output and stop_task. No PTY/interactive screen."""
    params=locals()
    if working_dir is None:params.pop('working_dir')
    return bridge._proxy('start_process',params)

@mcp.tool()
def write_stdin(task_id:str,text:str='',close:bool=False)->str:
    """Write UTF-8 input to a tracked interactive process; include newline when required. close=true sends EOF."""
    return bridge._proxy('write_stdin',locals())

@mcp.tool()
def read_output(task_id:str,offset:int=0,max_bytes:int=32000)->str:
    """Read tracked task output from a byte offset; reuse next_offset to continue. Reports task state and truncation."""
    return bridge._proxy('read_output',locals())

@mcp.tool()
def desktop(operation:dict):
    """Operate this Windows desktop through Orca's official helper. Requires the local panel's desktop switch.
    First tool=list_apps, then tool=get_app_state with app=<observed app>. For actions supply snapshotId returned by the last snapshot.
    Use observed element references, never guessed coordinates. Single-session desktop lease. Release after finishing.
    The local user can revoke at any time. Browser actions here operate the real desktop, not Orca's embedded browser.
    """
    result=bridge._rpc('desktop',{'operation':operation},timeout=50)
    snapshot=result.get('snapshot') or {}
    encoded=snapshot.pop('screenshotBase64',None)
    # A Windows screenshot path is informational; return the image itself to cloud models.
    content=[json.dumps(result,ensure_ascii=False)]
    if encoded:
        image_format='jpeg' if snapshot.get('screenshotMimeType')=='image/jpeg' else 'png'
        content.append(Image(data=base64.b64decode(encoded),format=image_format))
    return content

@mcp.tool()
def desktop_release()->str:
    """Release this session's exclusive desktop lease when finished."""
    return bridge._proxy('desktop_release',{})


