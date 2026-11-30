"""The public local-pc MCP catalog. Only the connection tool accepts a device ID."""
import asyncio
import functools
import inspect
import json
import os
import secrets

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.exceptions import McpError
import device_routing as routing
import pc_operations as operations
import vps_mcp as bridge
from workspace_transfer import transfer


def pc_list_devices() -> str:
    """Show computers paired to this workbench, their availability and this conversation's selection."""
    return json.dumps(routing.list_devices(), ensure_ascii=False)


def pc_connect(device_id: str | None = None, code: str | None = None) -> str:
    """Choose a PC once if several are registered, or submit the user's authenticator code if requested.

    In collaborator-exclusive mode, omit device_id to use the sole online PC.
    Other workbenches with several registered PCs keep a conversation selection.
    Returns the PC name, authorization state and, when authorized, its workspace.
    Never guess or repeat a code after an uncertain response.
    """
    return json.dumps(routing.connect(device_id, code, rpc=bridge._rpc), ensure_ascii=False)


def pc_end_control() -> str:
    """Only on the user's explicit request, end this conversation's PC authorization and stop its owned work."""
    with routing.operation(auto_select=True):
        result = bridge._rpc("end_pairing", {})
        bridge.control_auth.forget()
        return json.dumps(result, ensure_ascii=False)


def pc_send_to_pc(items: list[bridge.TransferItem], verify: bool = True) -> str:
    """Copy regular files under /workspace/transfers to the selected PC.

    Supply absolute server_path and windows_path. Up to 128 files (512 MiB per file, 1 GiB per call).
    Files over 10 MiB automatically use the direct route to protect relay traffic.
    Check the result for each file.
    """
    return transfer(items, verify, "upload")


def pc_fetch_from_pc(items: list[bridge.TransferItem], verify: bool = True) -> str:
    """Copy regular files from the selected PC into /workspace/transfers.

    Supply absolute server_path and windows_path. Up to 128 files (512 MiB per file, 1 GiB per call).
    Files over 10 MiB automatically use the direct route to protect relay traffic.
    Use pc_read to inspect PC files without transferring them.
    """
    return transfer(items, verify, "download")


CONNECTION_TOOLS = (pc_list_devices, pc_connect, pc_end_control)
WORK_TOOLS = (operations.pc_list_directory, operations.pc_glob, operations.pc_grep, operations.pc_read,
              operations.pc_edit, operations.pc_write, operations.pc_shell, pc_send_to_pc,
              pc_fetch_from_pc, operations.pc_desktop)
APPROVED_NAMES = frozenset(fn.__name__ for fn in (*CONNECTION_TOOLS, *WORK_TOOLS))
_REVIEWED_ACTIONS = frozenset({
    "pc_edit", "pc_write", "pc_shell", "pc_send_to_pc", "pc_desktop", "pc_end_control",
})
_REVIEW_TIMEOUT = 120
_REVIEW_PREVIEW_LIMIT = 16000


_REVIEW_FORM = {"type": "object", "properties": {}}
_CHALLENGE_FORM = {
    "type": "object",
    "properties": {"confirmation": {"type": "string"}},
    "required": ["confirmation"],
}


def _needs_review(name, arguments):
    if name == "pc_shell":
        return arguments.get("action") not in ("status", "read") or not arguments.get("task_id")
    if name == "pc_desktop":
        operation = arguments["operation"]
        action = operation.get("tool")
        if action in ("handshake", "list_apps", "list_windows", "release"):
            return False
        if action == "get_app_state":
            # The desktop backend treats restoring a window as a mutation.
            return "restoreWindow" in operation and operation["restoreWindow"] is not False
    return True


def _approval_message(name, arguments, request_id, *, device_id=None):
    preview = {key: value for key, value in arguments.items() if value is not None}
    for key in ("content", "old_text", "new_text"):
        if key in preview:
            preview[key] = {"characters": len(preview[key])}

    if name == "pc_desktop":
        operation = preview["operation"]
        action = operation.get("tool")
        if action in ("type_text", "paste_text", "set_value"):
            value = operation.get("value" if action == "set_value" else "text")
            preview["operation"] = {
                "tool": action,
                "app": operation.get("app"),
                "windowId": operation.get("windowId"),
                "characters": len(value) if isinstance(value, str) else None,
            }
    if "env" in preview:
        preview["env"] = {"variableNames": sorted(preview["env"])}

    rendered = json.dumps(preview, ensure_ascii=True, sort_keys=True)
    if len(rendered) > _REVIEW_PREVIEW_LIMIT:
        return None
    # T3 can remember approvals by exact message. A fresh ID makes any
    # approval for this invocation inapplicable to later invocations.
    target = f" on PC {device_id}" if device_id is not None else ""
    return f"Approve one Windows PC action{target} ({request_id})?\n{name} {rendered}"


def _require_review(fn, *, require_challenge):
    signature = inspect.signature(fn, eval_str=True)

    @functools.wraps(fn)
    async def call(*args, **kwargs):
        arguments = signature.bind(*args, **kwargs)
        arguments.apply_defaults()
        if not _needs_review(fn.__name__, arguments.arguments):
            return fn(*args, **kwargs)

        target = routing.operation_target()
        request_id = secrets.token_hex(16)
        request = _approval_message(fn.__name__, arguments.arguments, request_id,
                                    device_id=target[0] if target is not None else None)
        if request is None:
            return bridge._json({"error": "Windows PC action exceeds the review size limit", "executed": False})
        schema = _CHALLENGE_FORM if require_challenge else _REVIEW_FORM
        try:
            context = mcp.get_context().request_context
            decision = await asyncio.wait_for(
                context.session.elicit_form(request, schema, related_request_id=context.request_id),
                timeout=_REVIEW_TIMEOUT,
            )
        except (TimeoutError, McpError, RuntimeError):
            return bridge._json({"error": "Windows PC action did not receive approval", "executed": False})
        expected = {"confirmation": request_id} if require_challenge else {}
        if decision.action != "accept" or decision.content != expected:
            return bridge._json({"error": "Windows PC action was not approved", "executed": False})
        if target is not None:
            with routing.operation(expected=target):
                return fn(*args, **kwargs)
        return fn(*args, **kwargs)

    call.__signature__ = signature
    return call


class PCServer(FastMCP):
    def add_tool(self, fn, name=None, **options):
        if (name or fn.__name__) not in APPROVED_NAMES:
            return
        options['meta'] = {**(options.get('meta') or {}), 'anthropic/alwaysLoad': False}
        return super().add_tool(fn, name=name, **options)

    async def call_tool(self, name, arguments):
        if name not in APPROVED_NAMES or name == "pc_list_devices":
            return await super().call_tool(name, arguments)
        device_id = arguments.get("device_id") if name == "pc_connect" else None
        try:
            async with routing.pre_dispatch(device_id=device_id):
                return await super().call_tool(name, arguments)
        except ToolError as error:
            cause = error.__cause__
            if isinstance(cause, (routing.RoutingError, bridge.BridgeError)) and str(cause) == routing.DUAL_ONLINE:
                raise cause from None
            raise


def on_authorized_computer(fn):
    signature = inspect.signature(fn, eval_str=True)

    @functools.wraps(fn)
    def call(*args, **kwargs):
        def check_continuation():
            arguments = signature.bind(*args, **kwargs)
            arguments.apply_defaults()
            operations.check_continuation(fn.__name__, arguments.arguments)

        with routing.authorized_operation(bridge._rpc, before_control=check_continuation):
            return fn(*args, **kwargs)
    call.__signature__ = signature
    return call


mcp = PCServer('local-pc', instructions=(
    "Use these tools for work on the user's Windows computer. In collaborator-exclusive mode, work "
    "tools use the sole online PC. If both are online, ask the user to take one offline. Start fresh "
    "on a replacement PC, including fresh file pages and desktop snapshots. On other workbenches, "
    "work tools use the only registered PC directly. When several are registered, use pc_list_devices "
    "and pc_connect to choose the PC the user specifies. Keep that selection for the conversation. "
    "Respect local authorization; use pc_connect with the user's code only when required. "
    "Relative PC paths use this conversation's project directory. "
    "pc_send_to_pc and pc_fetch_from_pc copy across machines. "
    "Desktop interaction requires the local desktop permission. Never repeat a mutation after an unknown outcome."
))
review_mode = os.environ.get("ORCA_PC_REVIEW_ACTIONS")
for tool in (*CONNECTION_TOOLS, *WORK_TOOLS):
    handler = on_authorized_computer(tool) if tool in WORK_TOOLS else tool
    if review_mode and tool.__name__ in _REVIEWED_ACTIONS:
        handler = _require_review(handler, require_challenge=(review_mode != "1"))
    mcp.add_tool(handler)
