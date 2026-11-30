"""Work tools for the PC selected and authorized by the MCP provider."""

from __future__ import annotations

import base64
from collections import OrderedDict
import json
import math
import ntpath
import os
import re
import threading
from typing import Literal

from mcp.server.fastmcp import Image

import vps_mcp as bridge


_IMAGE_SUFFIXES = frozenset({".bmp", ".gif", ".ico", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"})
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")
_READ_DIGESTS = OrderedDict()
_READ_DIGESTS_LOCK = threading.Lock()
_MAX_READ_DIGESTS = 256
_MAX_WINDOWS_PATH = 32767

_SHELL_FIELDS = {
    "run": {"command", "working_dir", "env", "timeout", "max_output_chars"},
    "start": {"program", "args", "working_dir", "env", "interactive"},
    "status": {"task_id", "details"},
    "read": {"task_id", "offset", "max_bytes", "tail_lines"},
    "input": {"task_id", "text", "close"},
    "stop": {"task_id"},
}

_SEARCH_SCRIPT = r"""
$options = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:ORCA_PC_SEARCH_OPTIONS)) | ConvertFrom-Json
$state = @{ truncated = $false; finished = $false; scanned = 0; bytes = 0; chars = 0 }
$hits = [Collections.Generic.List[object]]::new()
$failures = [Collections.Generic.List[object]]::new()
$reparse = [IO.FileAttributes]::ReparsePoint
$directoryAttribute = [IO.FileAttributes]::Directory
$regexOptions = [Text.RegularExpressions.RegexOptions]::CultureInvariant
if ($options.glob) { $regexOptions = $regexOptions -bor [Text.RegularExpressions.RegexOptions]::IgnoreCase }
$pattern = $options.pattern
if ($options.literal) { $pattern = [regex]::Escape($pattern) }
try {
    $expression = [regex]::new($pattern, $regexOptions, [TimeSpan]::FromMilliseconds(50))
} catch {
    @{ error = 'Invalid search pattern'; details = $_.Exception.Message } | ConvertTo-Json -Compress
    return
}

function Add-SearchError([string]$item, [string]$message) {
    $state.truncated = $true
    if ($failures.Count -lt 10) {
        $failures.Add(@{ path = $item.Substring(0, [Math]::Min($item.Length, 1024));
                        error = $message.Substring(0, [Math]::Min($message.Length, 200)) })
    }
}

function Add-SearchMatch($row) {
    $cost = 160 + $row.path.Length + ([string]$row.relative_path).Length + ([string]$row.text).Length
    if ($state.chars + $cost -gt 120000) {
        $state.finished = $state.truncated = $true
        return
    }
    $hits.Add($row)
    $state.chars += $cost
    if ($hits.Count -ge $options.max_results) { $state.finished = $state.truncated = $true }
}

function Search-File([string]$item) {
    $remaining = 16MB - $state.bytes
    if ($remaining -le 0) { $state.finished = $state.truncated = $true; return }
    $reader = $null
    $stream = [IO.File]::Open($item, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
    try {
        $cap = [int][Math]::Min(2MB, $remaining)
        $buffer = [byte[]]::new([int][Math]::Min($cap, $stream.Length))
        $count = 0
        while ($count -lt $buffer.Length -and $watch.ElapsedMilliseconds -lt 3000) {
            $amount = $stream.Read($buffer, $count, $buffer.Length - $count)
            if ($amount -eq 0) { break }
            $count += $amount
        }
        $clipped = $stream.Length -gt $count
        $state.bytes += $count
        if ($clipped) { $state.truncated = $true }
        if ($count -eq 0 -or [Array]::IndexOf($buffer, [byte]0, 0, $count) -ge 0) { return }
        $reader = [IO.StringReader]::new([Text.Encoding]::UTF8.GetString($buffer, 0, $count))
        $lineNumber = 0
        while (-not $state.finished -and $watch.ElapsedMilliseconds -lt 3000) {
            $line = $reader.ReadLine()
            if ($null -eq $line) { break }
            $lineNumber++
            if ($clipped -and $reader.Peek() -lt 0 -and $buffer[$count - 1] -notin (10, 13)) { break }
            if ($lineNumber -eq 1) { $line = $line.TrimStart([char]0xFEFF) }
            $found = $expression.Match($line)
            if ($found.Success) {
                $at = [Math]::Max(0, [Math]::Min($found.Index - 120, $line.Length - 2000))
                $snippet = $line.Substring($at, [Math]::Min($line.Length - $at, 2000))
                Add-SearchMatch @{ path = $item; line = $lineNumber; text = $snippet;
                                   text_truncated = $line.Length -gt $snippet.Length }
            }
        }
    } finally {
        if ($null -ne $reader) { $reader.Dispose() }
        $stream.Dispose()
    }
}

$root = [IO.Path]::GetFullPath($options.path)
for ($ancestor = [IO.DirectoryInfo]::new($root); $null -ne $ancestor; $ancestor = $ancestor.Parent) {
    if (($ancestor.Attributes -band $reparse) -ne 0) {
        @{ error = 'Search directory or an ancestor is missing or is a reparse point'; path = $root } | ConvertTo-Json -Compress
        return
    }
}
$prefix = $root.TrimEnd('\', '/') + '\'
$pending = [Collections.Generic.Stack[string]]::new()
$pending.Push($root)
$watch = [Diagnostics.Stopwatch]::StartNew()
while ($pending.Count -gt 0 -and -not $state.finished -and $watch.ElapsedMilliseconds -lt 3000) {
    $folder = $pending.Pop()
    $iterator = $null
    try {
        if (([IO.File]::GetAttributes($folder) -band $reparse) -ne 0) { continue }
        $iterator = [IO.Directory]::EnumerateFileSystemEntries($folder).GetEnumerator()
        while (-not $state.finished -and $watch.ElapsedMilliseconds -lt 3000 -and $iterator.MoveNext()) {
            if ($state.scanned -ge 25000) { $state.finished = $state.truncated = $true; break }
            $item = $iterator.Current
            $state.scanned++
            try {
                $attributes = [IO.File]::GetAttributes($item)
                if (($attributes -band ($reparse -bor [IO.FileAttributes]::Device)) -ne 0) { continue }
                if (($attributes -band $directoryAttribute) -ne 0) {
                    if ($pending.Count -lt 5000) { $pending.Push($item) } else { $state.truncated = $true }
                    continue
                }
                if ($options.glob) {
                    $relative = $item.Substring($prefix.Length).Replace('\', '/')
                    if ($expression.IsMatch($relative)) { Add-SearchMatch @{ path = $item; relative_path = $relative } }
                } else {
                    Search-File $item
                }
            } catch {
                Add-SearchError $item $_.Exception.Message
            }
        }
    } catch {
        Add-SearchError $folder $_.Exception.Message
    } finally {
        if ($null -ne $iterator) { $iterator.Dispose() }
    }
}
if ($watch.ElapsedMilliseconds -ge 3000) { $state.truncated = $true }
@{ path = $root; matches = $hits.ToArray(); truncated = $state.truncated;
   scanned_entries = $state.scanned; errors = $failures.ToArray() } | ConvertTo-Json -Compress -Depth 5
"""


def _glob_segment(segment: str) -> str:
    parts = []
    index = 0
    while index < len(segment):
        char = segment[index]
        index += 1
        if char == "*":
            parts.append("[^/]*")
        elif char == "?":
            parts.append("[^/]")
        elif char == "[":
            negated = segment[index:index + 1] == "!"
            start = index + int(negated)
            stop = segment.find("]", start + int(segment[start:start + 1] == "]"))
            if stop <= start:
                raise ValueError("Glob has an unclosed character class")
            members = "".join(member if member == "-" else re.escape(member) for member in segment[start:stop])
            parts.append("[" + ("^" if negated else "") + members + "]")
            index = stop + 1
        else:
            parts.append(re.escape(char))
    return "".join(parts)


def _glob_expression(pattern: str) -> str:
    segments = pattern.replace("\\", "/").split("/")
    if any(segment in ("", ".", "..") for segment in segments) or ":" in pattern:
        raise ValueError("Use a relative glob pattern and set the search directory with path")
    if len(segments) == 1 and segments[0] != "**":
        segments.insert(0, "**")
    parts = [r"\A"]
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            parts.append(".*" if last else "(?:[^/]+/)*")
        else:
            parts.append(_glob_segment(segment))
            if not last:
                parts.append("/")
    return "".join(parts) + r"\z"


def _search(pattern: str, path: str | None, max_results: int, *, glob: bool = False, literal: bool = False) -> str:
    if (not isinstance(pattern, str) or not 1 <= len(pattern) <= 1000
            or any(char in pattern for char in "\0\r\n")):
        return bridge._json({"error": "Pattern must contain 1 to 1000 characters on one line without NUL"})
    if type(max_results) is not int or not 1 <= max_results <= 1000:
        return bridge._json({"error": "max_results must be between 1 and 1000"})
    if glob:
        try:
            pattern = _glob_expression(pattern)
        except ValueError as error:
            return bridge._json({"error": str(error)})
    try:
        # The worker validates the directory and resolves its project-relative path.
        directory = bridge._rpc("list_directory", {"path": path, "depth": 1, "max_entries": 1}, timeout=12)["path"]
        options = {"path": directory, "pattern": pattern, "max_results": max_results, "glob": glob, "literal": literal}
        # Pass data in a child-only environment variable. PowerShell source stays static.
        encoded = base64.b64encode(json.dumps(options, ensure_ascii=False).encode("utf-8")).decode("ascii")
        if len(encoded) > 30000:
            return bridge._json({"error": "Search directory and pattern exceed the Windows argument budget"})
        result = bridge._rpc("execute_command", {"command": _SEARCH_SCRIPT, "timeout": 12,
                                                    "max_output_chars": 1000000,
                                                    "env": {"ORCA_PC_SEARCH_OPTIONS": encoded}}, timeout=22)
    except bridge.BridgeError as error:
        return _rpc_error(error)
    if result.get("exit_code") != 0 or result.get("truncated"):
        return bridge._json({"error": "Windows search did not return a complete result", "stderr": result.get("stderr", "")})
    try:
        return bridge._json(json.loads(result["stdout"]))
    except (KeyError, TypeError, ValueError):
        return bridge._json({"error": "Windows search returned an invalid result"})


def _digest_scope():
    # Changing the PC workspace requires a new connection. A new epoch also
    # discards cached reads on a transient reconnect, so write users re-read.
    row = bridge.routing.current()
    project = json.loads(os.environ.get("ORCA_LOCAL_CONTEXT", "{}")).get("project", "default")
    return bridge.routing.session_id(), row["device_id"], row["epoch"], project


def _remember_read(scope, requested_path: str, result: dict) -> None:
    digest = result.get("sha256")
    absolute_path = result.get("path")
    if (not isinstance(digest, str) or not _SHA256.fullmatch(digest)
            or not isinstance(absolute_path, str) or not ntpath.splitdrive(absolute_path)[0]
            or not ntpath.isabs(absolute_path) or len(absolute_path) > _MAX_WINDOWS_PATH):
        return
    canonical_path = ntpath.normpath(absolute_path)
    aliases = {canonical_path}
    if len(requested_path) <= _MAX_WINDOWS_PATH:
        aliases.add(ntpath.normpath(requested_path))
    with _READ_DIGESTS_LOCK:
        # Keep the case of the paths because Windows directories can be case sensitive.
        # A later read via any known alias refreshes the digest for the other aliases.
        aliases.update(key[-1] for key, (target, _) in _READ_DIGESTS.items()
                       if key[:-1] == scope and target == canonical_path)
        for path in sorted(aliases):
            key = (*scope, path)
            _READ_DIGESTS[key] = canonical_path, digest
            _READ_DIGESTS.move_to_end(key)
        while len(_READ_DIGESTS) > _MAX_READ_DIGESTS:
            _READ_DIGESTS.popitem(last=False)


def _last_read_digest(path: str) -> str | None:
    if len(path) > _MAX_WINDOWS_PATH:
        return None
    key = (*_digest_scope(), ntpath.normpath(path))
    with _READ_DIGESTS_LOCK:
        cached = _READ_DIGESTS.get(key)
        if cached is not None:
            _READ_DIGESTS.move_to_end(key)
    return cached[1] if cached is not None else None


def _rpc_error(error: bridge.BridgeError) -> str:
    if error.details:
        return bridge._json(error.details)
    result = {"error": str(error)}
    if error.unknown:
        result["request_state"] = "unknown"
    return bridge._json(result)


def pc_list_directory(path: str | None = None, depth: int = 1, max_entries: int = 200) -> str:
    """List files and folders on the authorized Windows PC, including hidden entries.

    Omit path for the session's project folder or use a project-relative or absolute Windows path.
    Depth is 1–10 and max_entries is 1–5000. Links are identified and skipped during descent.
    Inspect truncated and errors before treating the result as exhaustive.
    """
    return bridge._proxy("list_directory", {"path": path, "depth": depth, "max_entries": max_entries})


def pc_glob(pattern: str, path: str | None = None, max_results: int = 100) -> str:
    """Find files by a case-insensitive Windows glob, such as **/*.py.

    * and ? match within a path component, [] matches a character class, and ** matches zero or
    more directory levels. A pattern without separators matches basenames recursively.
    Omit path to search the project folder. Results exclude directories and reparse points.
    Inspect truncated and errors before treating the result as exhaustive.
    """
    return _search(pattern, path, max_results, glob=True)


def pc_grep(pattern: str, path: str | None = None, max_results: int = 100, literal: bool = False) -> str:
    """Find lines matching a regular expression on the authorized Windows PC.

    Uses case-sensitive .NET regular expressions by default. Set literal=true for exact text.
    Searches UTF-8 files line by line below path and skips reparse points and NUL-containing files.
    Omit path to search the project folder. Matches include file paths, one-based lines and snippets.
    Inspect truncated and errors before treating the result as exhaustive.
    """
    return _search(pattern, path, max_results, literal=literal)


def pc_read(path: str, offset: int = 0, limit: int = 200, encoding: str = "utf-8",
            kind: Literal["auto", "text", "image"] = "auto", max_size: int = 1600):
    """Read a text page or view an image on the authorized Windows PC.

    Path is project-relative or absolute Windows. Text offsets are zero-based and displayed
    line numbers start at one. Use next_offset to continue a page. Long lines may be clipped.
    The full-file SHA-256 is remembered for a later edit or overwrite in this session.
    Auto recognizes common image suffixes. Set kind explicitly to override it. Image results
    contain a PNG preview up to max_size pixels per side, which may be scaled further for transport.
    """
    if kind not in ("auto", "text", "image"):
        return bridge._json({"error": "kind must be auto, text or image"})
    image_mode = kind == "image" or (kind == "auto" and ntpath.splitext(path)[1].lower() in _IMAGE_SUFFIXES)
    if image_mode:
        try:
            result = bridge._rpc("read_image", {"path": path, "max_size": max_size})
        except bridge.BridgeError as error:
            return _rpc_error(error)
        try:
            data = base64.b64decode(result["base64"], validate=True)
        except (KeyError, TypeError, ValueError):
            return bridge._json({"error": "Windows worker returned invalid image data"})
        metadata = {key: value for key, value in result.items() if key != "base64"}
        return [bridge._json(metadata), Image(data=data, format="png")]

    scope = _digest_scope()
    try:
        result = bridge._rpc("read_file", {"path": path, "offset": offset, "limit": limit, "encoding": encoding})
    except bridge.BridgeError as error:
        return _rpc_error(error)
    _remember_read(scope, path, result)
    content = result["content"]
    next_offset = offset + (content.count("\n") + 1 if content else 0)
    result["next_offset"] = next_offset if content and next_offset < result["total_lines"] else None
    return bridge._json(result)


def pc_edit(path: str, old_text: str, new_text: str, expected_sha256: str | None = None,
            replace_all: bool = False) -> str:
    """Replace exact text in one UTF-8 Windows file. Read it first with pc_read.

    Uses the latest successful text read of this path unless expected_sha256 is supplied.
    The worker refuses stale content and multiple matches unless replace_all is true.
    """
    digest = expected_sha256 if expected_sha256 is not None else _last_read_digest(path)
    if digest is None:
        return bridge._json({"error": "Read this text file with pc_read before editing, or supply its expected_sha256"})
    return bridge._proxy("edit_file", {"path": path, "old_text": old_text, "new_text": new_text,
                                      "expected_sha256": digest, "replace_all": replace_all})


def pc_write(path: str, content: str, expected_sha256: str | None = None) -> str:
    """Write a UTF-8 file atomically on the authorized Windows PC.

    A recent text read or an explicit expected_sha256 enables a checked overwrite. Without a digest,
    the worker creates a new file and refuses an existing path. Read the file again after a conflict.
    """
    digest = expected_sha256 if expected_sha256 is not None else _last_read_digest(path)
    return bridge._proxy("write_file", {"path": path, "content": content, "expected_sha256": digest})


def pc_shell(command: str | None = None, action: Literal["run", "start", "status", "read", "input", "stop"] = "run",
             program: str | None = None, args: list[str] | None = None, working_dir: str | None = None,
             env: dict[str, str] | None = None, timeout: float | None = None, max_output_chars: int | None = None,
             interactive: bool | None = None, task_id: str | None = None, details: bool | None = None,
             offset: int | None = None, max_bytes: int | None = None, text: str | None = None,
             close: bool | None = None, tail_lines: int | None = None) -> str:
    """Run PowerShell or manage an owned task on the selected, authorized Windows PC.

    run (default) takes command and returns stdout, stderr, exit_code and task_id. Timeout defaults
    to 60 seconds and accepts (0, 60]. Inline output defaults to 200000 characters (limit 1000000).
    start takes an absolute Windows program and literal args, returning a task_id immediately.
    Stdin is available by default. Set interactive=false for an ordinary background process.
    Both run and start default to this session's project directory. working_dir can be an absolute
    Windows directory, and env applies to that child process only.
    status takes an optional task_id and details flag. read takes task_id, a byte offset (default 0)
    and max_bytes (default 32000, maximum 1 MiB). Use next_offset to continue reading merged output.
    Set tail_lines for a log tail. Omit offset and max_bytes when requesting a tail.
    input takes task_id and text, including any required newline. close=true sends EOF. Uses pipes.
    stop takes task_id and returns the worker's process-tree cleanup result.
    Use only task_ids returned in this session for this PC. Inspect status after an unknown outcome.
    """
    supplied = {key for key, value in locals().items() if key != "action" and value is not None}
    try:
        if action not in _SHELL_FIELDS:
            raise ValueError("action must be run, start, status, read, input or stop")
        unexpected = supplied - _SHELL_FIELDS[action]
        if unexpected:
            raise ValueError(f"Unexpected parameters for {action}: {', '.join(sorted(unexpected))}")
        if action == "status":
            return bridge.check_status(task_id, details if details is not None else False)
        if action in ("stop", "read", "input"):
            reference = bridge._task_identifier(task_id)
            if action == "stop":
                return bridge.stop_task(reference)
            if action == "read":
                if tail_lines is not None:
                    if offset is not None or max_bytes is not None:
                        raise ValueError("Use tail_lines without offset or max_bytes")
                    return bridge.read_log(reference, tail_lines)
                return bridge._proxy("read_output", {"task_id": reference, "offset": 0 if offset is None else offset,
                                                     "max_bytes": 32000 if max_bytes is None else max_bytes})
            return bridge._proxy("write_stdin", {"task_id": reference, "text": "" if text is None else text,
                                                 "close": False if close is None else close})

        params = {}
        if working_dir is not None:
            params["working_dir"] = bridge._windows_path(working_dir)
        if env is not None:
            params["env"] = bridge._environment(env)
        if action == "start":
            if args is not None and (not isinstance(args, list) or any(not isinstance(arg, str) or "\0" in arg for arg in args)):
                raise ValueError("args must be a list of strings without NUL")
            if interactive is not None and type(interactive) is not bool:
                raise ValueError("interactive must be boolean")
            params.update(program=bridge._windows_path(program), args=args)
            return bridge._proxy("start_task" if interactive is False else "start_process", params)

        timeout = 60 if timeout is None else timeout
        max_output_chars = 200000 if max_output_chars is None else max_output_chars
        if not isinstance(command, str) or not command.strip() or "\0" in command:
            raise ValueError("command must be a nonempty PowerShell string without NUL")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not 0 < timeout <= 60 or not math.isfinite(timeout)):
            raise ValueError("timeout must be in (0, 60]. Use start for longer tasks")
        if type(max_output_chars) is not int or not 0 <= max_output_chars <= 1000000:
            raise ValueError("max_output_chars must be in [0, 1000000]")
        params.update(command=command, timeout=timeout, max_output_chars=max_output_chars)
        return bridge._proxy("execute_command", params, timeout=timeout + 10)
    except ValueError as error:
        result = {"error": str(error)}
        if action == "run":
            result.update(execution_state="not_started", stdout="", stderr="", exit_code=None, truncated=False)
        return bridge._json(result)


def pc_desktop(operation: dict):
    """Use the real Windows desktop through the PC's local desktop switch and session lease.

    Pass {"tool":"list_apps"}, then {"tool":"get_app_state","app":"<observed app>"} to observe.
    Actions use the latest snapshotId and observed element records or screenshot coordinates.
    Official helper actions include click, scroll, drag, type_text, press_key and hotkey.
    Verify changes with a fresh snapshot. Pass {"tool":"release"} to release the lease when done.
    The local desktop switch must be enabled for observations and actions.
    """
    if operation.get("tool") == "release":
        if operation != {"tool": "release"}:
            return bridge._json({"error": "Use only the tool field to release the desktop lease"})
        return bridge._proxy("desktop_release", {})
    try:
        result = bridge._rpc("desktop", {"operation": operation}, timeout=50)
    except bridge.BridgeError as error:
        return _rpc_error(error)
    snapshot = result.get("snapshot") or {}
    encoded = snapshot.get("screenshotBase64")
    if not encoded:
        return bridge._json(result)
    try:
        data = base64.b64decode(encoded, validate=True)
    except (TypeError, ValueError):
        return bridge._json({"error": "Windows worker returned invalid screenshot data", "request_state": "unknown"})
    metadata = {key: value for key, value in snapshot.items() if key != "screenshotBase64"}
    image_format = "jpeg" if metadata.get("screenshotMimeType") == "image/jpeg" else "png"
    return [bridge._json({**result, "snapshot": metadata}), Image(data=data, format=image_format)]
