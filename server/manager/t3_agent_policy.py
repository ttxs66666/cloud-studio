"""Render per-instance agent policy for the isolated T3 runtime.

The installer must mount the generated Claude policy files read-only and gate
T3's own provider-management, terminal, and filesystem capabilities separately.
No existing configuration, credentials, or device registry is used as a seed.
"""

import json
import re
from pathlib import Path


RUNTIME_DIR = "/runtime/t3-policy"
CLAUDE_PROFILE = "/home/orca/.claude"
CLAUDE_BINARY = "/usr/bin/claude"
PROJECT_DIR = "/workspace/projects"
CLAUDE_MANAGED_SETTINGS = "/etc/claude-code/managed-settings.json"
CODEX_HOME = "/home/orca/.codex"
CODEX_REQUIREMENTS = "/etc/codex/requirements.toml"

CLAUDE_BUILTINS = (
    "ToolSearch", "WaitForMcpServers", "AskUserQuestion",
    "TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "TaskStop", "TodoWrite",
    "CronCreate", "CronList", "CronDelete", "ScheduleWakeup",
    "PushNotification", "EnterPlanMode", "ExitPlanMode",
)
CLAUDE_DENIED_TOOLS = (
    "Bash", "PowerShell", "Read", "Write", "Edit", "NotebookEdit", "Glob", "Grep",
    "Agent", "Monitor",
)
PC_TOOL_NAMES = (
    "pc_list_devices", "pc_connect", "pc_end_control", "pc_list_directory", "pc_glob",
    "pc_grep", "pc_read", "pc_edit", "pc_write", "pc_shell", "pc_send_to_pc",
    "pc_fetch_from_pc", "pc_desktop",
)
_PC_COMMAND = "/usr/bin/python3"
_PC_ARGS = ("-I", "/runtime/run-python.py", "/runtime/cloud/local_mcp.py")
_PC_ENV = {
    "ORCA_PC_REGISTRY": "/home/orca/t3/relay/registry.json",
    "ORCA_PC_SELECTIONS": "/home/orca/t3/selections",
}

_PROJECT_GUIDE = """# Work on the connected Windows PC

Use the instance's `local-pc` MCP tools for the user's files, desktop and commands.
The server workspace supports the conversation and file transfers. Do not run
project commands, scripts, builds or tests on the server. If the required PC is
unavailable, report that and wait for it to reconnect.

Only upload or download small files between the server and the remote computer.
Server bandwidth is very limited.

- Use `pc_list_devices` to identify the registered PC. If several devices match,
  ask the user which one to use. Use `pc_connect` when selection or authorization
  is needed and honor the device's access controls. Use `pc_end_control` when
  the user asks to end control or wants the next access to require verification.
- Use `pc_list_directory`, `pc_glob`, `pc_grep`, `pc_read`, `pc_edit`, `pc_write`,
  and `pc_shell` for project work. An omitted directory uses the selected PC's
  project directory. Inspect file contents before editing. Check reported errors,
  exit status, conflicts and truncation.
- Use `pc_send_to_pc` and `pc_fetch_from_pc` for explicit transfers. Give each
  `server_path` as an absolute path under `/workspace/transfers`. Confirm the
  returned results before saying a write or transfer succeeded.
- Use `pc_desktop` when the user needs a GUI action and desktop access is enabled.
  Release the desktop when finished. Preserve the active VPN, proxy, network
  adapter and access channel. Never deliberately interrupt the connection.
"""
CLAUDE_PROJECT_GUIDE = _PROJECT_GUIDE + "\nUse `session-clock.wait` for a short wait of 1 to 60 seconds.\n"
CODEX_PROJECT_GUIDE = _PROJECT_GUIDE


def _namespace_path(value, parent):
    if (not isinstance(value, str) or not value.startswith(parent + "/")
            or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", part) or part in {".", ".."}
                   for part in value[1:].split("/"))):
        raise ValueError(f"Expected a canonical instance path below {parent}")
    return value


def _json_bytes(value):
    return (json.dumps(value, indent=2) + "\n").encode("utf-8")


def _pc_descriptor(provider):
    return {
        "type": "stdio", "command": _PC_COMMAND, "args": list(_PC_ARGS),
        "env": {**_PC_ENV, "ORCA_LOCAL_AGENT": f"T3 {provider}"},
    }


# Claude Agent SDK 0.3.321 sends settings, tool grants, and dynamic MCP entries
# through its CLI arguments. Rebuild those arguments from the instance policy.
# MCP control messages on the SDK stream remain controlled by the trusted T3
# backend. Arbitrary clients must never get direct access to that stream.
_CLAUDE_LAUNCHER = r'''
import os
from pathlib import Path
import re
import stat
import sys

INFO = {("--version",), ("-v",), ("--help",), ("-h",),
        ("auth", "status"), ("auth", "status", "--json"), ("auth", "status", "--text"),
        ("auth", "login"), ("auth", "login", "--sso"), ("auth", "login", "--console"),
        ("auth", "login", "--claudeai"), ("auth", "logout")}
PASS_VALUE = {"--input-format", "--output-format", "--model", "--fallback-model", "--effort",
              "--max-turns", "--max-budget-usd", "--task-budget", "--max-thinking-tokens",
              "--thinking", "--thinking-display", "--json-schema", "--resume", "-r",
              "--resume-session-at", "--resume-drops-turn", "--session-id",
              "--prompt-suggestions", "--permission-prompt-tool", "--permission-prompts",
              "--autocompact"}
PASS_SWITCH = {"-p", "--print", "--verbose", "--continue", "--fork-session", "--no-session-persistence",
               "--include-partial-messages", "--include-hook-events", "--replay-user-messages",
               "--exclude-dynamic-system-prompt-sections"}
REPLACE_VALUE = {"--allowed-tools", "--allowedTools", "--disallowed-tools", "--disallowedTools",
                 "--tools", "--setting-sources", "--settings", "--mcp-config",
                 "--append-system-prompt", "--system-prompt-snapshot", "--permission-mode",
                 "--debug-file"}
REPLACE_SWITCH = {"--strict-mcp-config", "--allow-dangerously-skip-permissions",
                  "--dangerously-skip-permissions", "--debug"}
PROXY_ENV = {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
             "http_proxy", "https_proxy", "no_proxy", "all_proxy"}
SESSION_ID = re.compile(r"[a-fA-F0-9-]{1,64}")


def session_arguments(arguments):
    output = []
    index = 0
    while index < len(arguments):
        arg = arguments[index]
        index += 1
        name, sep, value = arg.partition("=")
        if name in PASS_SWITCH | REPLACE_SWITCH:
            if sep:
                raise ValueError
            if name in PASS_SWITCH:
                output.append(arg)
            continue
        if name not in PASS_VALUE | REPLACE_VALUE:
            raise ValueError
        if not sep:
            if index >= len(arguments) or arguments[index].startswith("-"):
                raise ValueError
            value = arguments[index]
            index += 1
        if name == "--permission-mode" and value == "plan":
            output.append("--permission-mode=plan")
        if name in {"--resume", "-r", "--session-id"} and not SESSION_ID.fullmatch(value):
            raise ValueError
        if name == "--permission-prompt-tool" and value != "stdio":
            raise ValueError
        if name in PASS_VALUE:
            output.append(f"{name}={value}")
    if not ({"--input-format=stream-json", "--output-format=stream-json"} <= set(output)):
        raise ValueError
    return [*output, *FIXED_FLAGS]


def main():
    arguments = tuple(sys.argv[1:])
    env = {name: os.environ[name] for name in PROXY_ENV if name in os.environ}
    env.update(HOME=HOME, CLAUDE_CONFIG_DIR=PROFILE, PATH="/runtime/bin:/usr/bin",
               LANG="C.UTF-8", LC_ALL="C.UTF-8", TERM="dumb", TMPDIR="/tmp",
               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1",
               CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_COUNT="2",
               GIT_CONFIG_KEY_0="core.fsmonitor", GIT_CONFIG_VALUE_0="false",
               GIT_CONFIG_KEY_1="core.hooksPath", GIT_CONFIG_VALUE_1="/dev/null")
    try:
        profile = os.stat(PROFILE, follow_symlinks=False)
        if (not stat.S_ISDIR(profile.st_mode) or stat.S_IMODE(profile.st_mode) != 0o700
                or profile.st_uid != os.getuid()):
            raise ValueError
        if arguments not in INFO:
            arguments = session_arguments(arguments)
            env.update(CLAUDE_CODE_ENTRYPOINT="sdk-ts", ENABLE_TOOL_SEARCH="auto")
        if not Path.cwd().is_relative_to(PROJECT_DIR):
            os.chdir(PROJECT_DIR)
    except (OSError, ValueError):
        print("T3 Claude launcher rejected an unsupported launch or an unsafe profile.", file=sys.stderr)
        return 64
    os.execve(BINARY, [BINARY, *arguments], env)


if __name__ == "__main__":
    raise SystemExit(main())
'''


def render_claude_files(*, runtime_dir=RUNTIME_DIR, profile_dir=CLAUDE_PROFILE,
                        claude_binary=CLAUDE_BINARY):
    """Return absolute in-namespace paths and (payload, mode) for Claude only."""
    runtime_dir = _namespace_path(runtime_dir, "/runtime")
    profile_dir = _namespace_path(profile_dir, "/home/orca")
    claude_binary = _namespace_path(claude_binary, "/usr/bin")
    mcp_config = runtime_dir + "/mcp.json"
    clock_path = runtime_dir + "/session-clock.py"
    guide_path = runtime_dir + "/CLAUDE.md"
    guide = CLAUDE_PROJECT_GUIDE.encode("utf-8")
    clock_args = ("-I", "-B", clock_path)
    flags = (
        "--restricted", "--no-chrome", "--disable-slash-commands",
        "--tools=" + ",".join(CLAUDE_BUILTINS),
        "--disallowedTools=" + ",".join(CLAUDE_DENIED_TOOLS),
        "--system-prompt-snapshot=off", "--strict-mcp-config",
        "--mcp-config=" + mcp_config, "--append-system-prompt-file=" + guide_path,
    )
    launcher_vars = {
        "HOME": "/home/orca", "PROFILE": profile_dir, "BINARY": claude_binary,
        "PROJECT_DIR": PROJECT_DIR, "FIXED_FLAGS": flags,
    }
    launcher = "#!/usr/bin/python3 -IB\n" + "\n".join(
        f"{key} = {value!r}" for key, value in launcher_vars.items()
    ) + "\n" + _CLAUDE_LAUNCHER
    managed_settings = {
        "allowManagedPermissionRulesOnly": True,
        "permissions": {
            "deny": list(CLAUDE_DENIED_TOOLS),
            "disableBypassPermissionsMode": "disable",
            "disableAutoMode": "disable",
        },
        "allowManagedMcpServersOnly": True,
        "allowedMcpServers": [
            {"serverCommand": [_PC_COMMAND, *_PC_ARGS]},
            {"serverCommand": [_PC_COMMAND, *clock_args]},
        ],
        "disableAllHooks": True,
        "disableWorkflows": True,
    }
    servers = {
        "local-pc": _pc_descriptor("Claude"),
        "session-clock": {"type": "stdio", "command": _PC_COMMAND, "args": list(clock_args)},
    }
    clock = Path(__file__).with_name("t3_session_clock.py").read_bytes()
    return {
        runtime_dir + "/claude": (launcher.encode("utf-8"), 0o755),
        mcp_config: (_json_bytes({"mcpServers": servers}), 0o644),
        clock_path: (clock, 0o644),
        CLAUDE_MANAGED_SETTINGS: (_json_bytes(managed_settings), 0o644),
        guide_path: (guide, 0o644),
        PROJECT_DIR + "/CLAUDE.md": (guide, 0o644),
    }


def provider_instances(*, runtime_dir=RUNTIME_DIR, profile_dir=CLAUDE_PROFILE):
    """Official T3 0.1.11 provider settings. Claude sign-in remains per instance."""
    runtime_dir = _namespace_path(runtime_dir, "/runtime")
    profile_dir = _namespace_path(profile_dir, "/home/orca")
    return {
        "claudeAgent": {
            "driver": "claudeAgent", "displayName": "Claude", "enabled": True,
            "config": {"binaryPath": runtime_dir + "/claude", "homePath": profile_dir},
        },
        "codex": {
            "driver": "codex", "displayName": "Codex", "enabled": False,
            "config": {"binaryPath": runtime_dir + "/disabled-codex", "homePath": CODEX_HOME},
        },
        "antigravity": {
            "driver": "antigravity", "displayName": "Antigravity", "enabled": False,
            "config": {"binaryPath": runtime_dir + "/disabled-antigravity"},
        },
    }


def render_codex_candidate_files(*, runtime_dir=RUNTIME_DIR):
    """Return an inactive Codex policy candidate, with no binary or login seed.

    As of T3 0.1.11, turn-level policies can request more permissive execution
    and Codex App Server also has separate filesystem/command endpoints. This
    candidate config is no substitute for validating the full provider boundary.
    """
    runtime_dir = _namespace_path(runtime_dir, "/runtime")
    pc = _pc_descriptor("Codex")
    bridge = runtime_dir + "/codex-local-pc"
    # Codex requirements pin the executable and arguments, but not its config
    # environment. The bridge owns the tenant coordinates regardless of any
    # env overrides a future Codex session might add to its MCP definition.
    bridge_env = {"HOME": "/home/orca", "PATH": "/runtime/bin:/usr/bin", "LANG": "C.UTF-8", **pc["env"]}
    bridge_source = (
        '#!/usr/bin/python3 -IB\nimport os\nimport sys\n\n'
        'if len(sys.argv) != 1:\n    raise SystemExit(64)\n'
        f'os.execve({pc["command"]!r}, {[pc["command"], *pc["args"]]!r}, {bridge_env!r})\n'
    )
    features = (
        "shell_tool", "shell_snapshot", "apps", "plugins", "hooks", "multi_agent", "multi_agent_v2",
        "browser_use", "computer_use", "skill_mcp_dependency_install",
    )
    feature_settings = "[features]\n" + "".join(f"{name} = false\n" for name in features)
    configuration = (
        'approval_policy = "never"\nsandbox_mode = "read-only"\nweb_search = "disabled"\n'
        'cli_auth_credentials_store = "file"\n\n[agents]\nenabled = false\n\n'
        + feature_settings + '\n[mcp_servers.local-pc]\n'
        + f'command = {json.dumps(bridge)}\nargs = []\n'
        + f'enabled_tools = {json.dumps(PC_TOOL_NAMES)}\n'
    )
    requirements = (
        'allowed_approval_policies = ["never"]\nallowed_sandbox_modes = ["read-only"]\n'
        'allowed_web_search_modes = ["disabled"]\nallow_managed_hooks_only = true\n\n'
        + feature_settings + '\n[mcp_servers.local-pc.identity]\n'
        + f'command = {{ executable = {json.dumps(bridge)}, args = [] }}\n'
    )
    return {
        bridge: (bridge_source.encode("utf-8"), 0o755),
        CODEX_HOME + "/config.toml": (configuration.encode("utf-8"), 0o600),
        CODEX_REQUIREMENTS: (requirements.encode("utf-8"), 0o644),
        PROJECT_DIR + "/AGENTS.md": (CODEX_PROJECT_GUIDE.encode("utf-8"), 0o644),
    }
