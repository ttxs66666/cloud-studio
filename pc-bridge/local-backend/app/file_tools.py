"""Bounded local file tools. This is a convenience boundary, NOT a sandbox.

Absolute paths deliberately use the service account's normal filesystem access.
Shell commands running as that account bypass these checks. Hash checks narrow
accidental write races; they do not eliminate hostile filesystem TOCTOU races.
"""

from __future__ import annotations

import base64
from collections import deque
from contextlib import nullcontext
import fnmatch
import hashlib
import io
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import tempfile
import time


class FileTools:
    MAX_TEXT_BYTES = 32 * 1024 * 1024
    MAX_IMAGE_BYTES = 24 * 1024 * 1024
    # The HTTP bridge has an 8 MiB JSON limit. Keep the base64 payload below
    # 5 MiB, leaving ample room for metadata and JSON framing.
    MAX_IMAGE_BASE64_BYTES = 5 * 1024 * 1024
    MAX_OUTPUT_CHARS = 256 * 1024
    MAX_SCAN_ENTRIES = 25_000
    SEARCH_SECONDS = 3.0
    SEARCH_FILE_BYTES = 2 * 1024 * 1024
    SEARCH_TOTAL_BYTES = 16 * 1024 * 1024

    def __init__(self, workspace, commit_guard=None):
        self.commit_guard = commit_guard or nullcontext
        self.workspace = Path(workspace).expanduser().resolve(strict=True)
        if not self.workspace.is_dir():
            raise ValueError("workspace must be an existing directory")

    def _path(self, path=None):
        if path is None:
            return self.workspace
        raw = os.fspath(path)
        if not isinstance(raw, str) or not raw:
            raise ValueError("path must be a nonempty string")
        if any(ord(c) < 32 for c in raw) or raw.startswith(("\\\\?\\", "\\\\.\\", "\\??\\")):
            raise ValueError("device and control-character paths are forbidden")
        win = PureWindowsPath(raw)
        remainder = raw[len(win.drive):] if win.drive else raw
        if ":" in remainder or any(c in raw for c in '<>|"*?'):
            raise ValueError("alternate data streams and special paths are forbidden")
        for part in win.parts:
            if part in (win.anchor, ".", ".."):
                continue
            if part.endswith((" ", ".")) or re.fullmatch(
                r"(?i)(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|CLOCK\$|COM[1-9¹²³]|LPT[1-9¹²³])", part.split(".")[0]
            ):
                raise ValueError("reserved Windows path component")
        # Drive-relative C:foo and rooted-without-drive \\foo are ambiguous.
        if os.name == "nt" and not win.is_absolute() and (win.drive or win.root):
            raise ValueError("use a fully absolute or workspace-relative path")
        target = Path(raw)
        absolute = target.is_absolute()
        target = Path(os.path.abspath(target if absolute else self.workspace / target))
        resolved = target.resolve(strict=False)
        if not absolute and not resolved.is_relative_to(self.workspace):
            raise ValueError("relative path escapes workspace")
        return target

    @staticmethod
    def _signature(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)

    @staticmethod
    def _is_link(path):
        info = path.lstat()
        return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)

    @staticmethod
    def _expected(value):
        if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", value):
            raise ValueError("expected_sha256 must be a 64-character SHA-256 hex digest")
        return value.lower()

    def _read_bytes(self, path, maximum):
        with path.open("rb") as handle:
            before = os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("path must be a regular file")
            if before.st_size > maximum:
                raise ValueError(f"file exceeds {maximum} byte limit")
            data = handle.read(maximum + 1)
            after = os.fstat(handle.fileno())
        if len(data) > maximum:
            raise ValueError(f"file exceeds {maximum} byte limit")
        if self._signature(before) != self._signature(after):
            raise OSError("file changed while reading")
        return data, self._signature(after)

    def _check_hash(self, path, expected):
        data, signature = self._read_bytes(path, self.MAX_TEXT_BYTES)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("SHA-256 conflict: file changed; read it again")
        return signature

    def _atomic_write(self, path, data, expected=None):
        if len(data) > self.MAX_TEXT_BYTES:
            raise ValueError("content exceeds text file size limit")
        original_mode = None
        if expected is not None:
            if self._is_link(path):
                raise ValueError("cannot replace a filesystem link")
            self._check_hash(path, expected)
            original_mode = stat.S_IMODE(path.stat().st_mode)
        with self.commit_guard():
            fd, temporary = tempfile.mkstemp(prefix=".orcalocal-", dir=path.parent)
        temp = Path(temporary)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if original_mode is not None:
                os.chmod(temp, original_mode)
            if expected is not None:
                self._check_hash(path, expected)  # Recheck immediately before replace.
            with self.commit_guard():
                if expected is None:
                    # Atomic no-clobber publication; never overwrite an existing path.
                    os.link(temp, path)
                else:
                    os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
        return {"path": str(path), "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def read_file(self, path, offset=0, limit=200, encoding="utf-8"):
        """Read zero-based line pages; displayed line numbers are one-based."""
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 10000:
            raise ValueError("offset must be nonnegative; limit must be 1..10000")
        target = self._path(path)
        data, _ = self._read_bytes(target, self.MAX_TEXT_BYTES)
        try:
            lines = data.decode(encoding).splitlines()
        except (UnicodeError, LookupError) as exc:
            raise ValueError(f"cannot decode file with {encoding}") from exc
        output, remaining = [], self.MAX_OUTPUT_CHARS
        clipped = False
        for index in range(offset, min(offset + limit, len(lines))):
            line = f"{index + 1}: {lines[index]}"
            cost = len(line) + bool(output)
            if cost > remaining:
                if remaining > bool(output):
                    output.append(line[:remaining - bool(output)])
                clipped = True
                break
            output.append(line)
            remaining -= cost
        return {"path": str(target), "content": "\n".join(output), "offset": offset,
                "limit": limit, "total_lines": len(lines),
                "truncated": clipped or offset + limit < len(lines),
                "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}

    def write_file(self, path, content, expected_sha256=None):
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        expected = None if expected_sha256 is None else self._expected(expected_sha256)
        return self._atomic_write(self._path(path), content.encode("utf-8"), expected)

    def edit_file(self, path, old_text, new_text, expected_sha256, replace_all=False):
        if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
            raise ValueError("old_text must be nonempty and new_text must be a string")
        if type(replace_all) is not bool:
            raise ValueError("replace_all must be boolean")
        expected = self._expected(expected_sha256)
        target = self._path(path)
        data, _ = self._read_bytes(target, self.MAX_TEXT_BYTES)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("SHA-256 conflict: file changed; read it again")
        try:
            text = data.decode("utf-8")
        except UnicodeError as exc:
            raise ValueError("edit_file requires UTF-8 text") from exc
        count = text.count(old_text)
        first = text.find(old_text)
        ambiguous = first >= 0 and text.find(old_text, first + 1) >= 0
        if count == 0 or (ambiguous and not replace_all):
            raise ValueError(f"old_text has {count} matches; require one or use replace_all")
        result = self._atomic_write(target, text.replace(old_text, new_text).encode("utf-8"), expected)
        result["replacements"] = count
        return result

    def _walk(self, root, depth, budget):
        queue = deque([(root, 0)])
        while queue:
            directory, level = queue.popleft()
            if self._is_link(directory):
                budget["truncated"] = True
                continue
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if budget["scanned"] >= self.MAX_SCAN_ENTRIES or time.monotonic() >= budget["deadline"]:
                            budget["truncated"] = True
                            return
                        budget["scanned"] += 1
                        item = Path(entry.path)
                        try:
                            info = entry.stat(follow_symlinks=False)
                            linked = stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)
                            is_dir = stat.S_ISDIR(info.st_mode)
                            yield item, info, linked, level + 1
                            if is_dir and not linked and (depth is None or level + 1 < depth):
                                queue.append((item, level + 1))
                        except OSError as exc:
                            budget["truncated"] = True
                            if len(budget["errors"]) < 10:
                                budget["errors"].append({"path": str(item), "error": str(exc)[:200]})
            except OSError as exc:
                budget["truncated"] = True
                if len(budget["errors"]) < 10:
                    budget["errors"].append({"path": str(directory), "error": str(exc)[:200]})

    def _budget(self):
        return {"scanned": 0, "deadline": time.monotonic() + self.SEARCH_SECONDS,
                "truncated": False, "errors": []}

    def search_files(self, pattern, path=None, content=False, max_results=100):
        if not isinstance(pattern, str) or not pattern or len(pattern) > 1000:
            raise ValueError("pattern must contain 1..1000 characters")
        if type(content) is not bool or type(max_results) is not int or not 1 <= max_results <= 1000:
            raise ValueError("content must be boolean; max_results must be 1..1000")
        if content and ("\n" in pattern or "\r" in pattern):
            raise ValueError("content search uses a single-line literal")
        root = self._path(path)
        if not root.is_dir():
            raise ValueError("search path must be a directory")
        budget, results, total_bytes, output_chars = self._budget(), [], 0, 0
        for item, info, linked, _ in self._walk(root, None, budget):
            if linked or not stat.S_ISREG(info.st_mode):
                continue
            relative = item.relative_to(root).as_posix()
            if not content:
                if fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(item.name, pattern):
                    results.append({"path": str(item), "relative_path": relative})
                    output_chars += len(str(item)) + len(relative)
            else:
                remaining = self.SEARCH_TOTAL_BYTES - total_bytes
                if remaining <= 0:
                    budget["truncated"] = True
                    break
                cap = min(self.SEARCH_FILE_BYTES, remaining)
                try:
                    with item.open("rb") as handle:
                        data = handle.read(cap + 1)
                    total_bytes += len(data)
                    if len(data) > cap:
                        budget["truncated"] = True
                        data = data[:cap]
                    if b"\0" in data:
                        continue
                    for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
                        if time.monotonic() >= budget["deadline"]:
                            budget["truncated"] = True
                            break
                        if pattern in line:
                            snippet = line[:2000]
                            results.append({"path": str(item), "line": number, "text": snippet,
                                            "text_truncated": len(line) > len(snippet)})
                            output_chars += len(str(item)) + len(snippet)
                            if len(results) >= max_results or output_chars >= self.MAX_OUTPUT_CHARS:
                                break
                except OSError as exc:
                    budget["truncated"] = True
                    if len(budget["errors"]) < 10:
                        budget["errors"].append({"path": str(item), "error": str(exc)[:200]})
            if len(results) >= max_results or output_chars >= self.MAX_OUTPUT_CHARS:
                # Conservative: reaching a bound is never reported as exhaustive.
                budget["truncated"] = True
                break
        return {"path": str(root), "matches": results, "truncated": budget["truncated"],
                "scanned_entries": budget["scanned"], "errors": budget["errors"]}

    def list_directory(self, path=None, depth=1, max_entries=200):
        if type(depth) is not int or not 1 <= depth <= 10 or type(max_entries) is not int or not 1 <= max_entries <= 5000:
            raise ValueError("depth must be 1..10; max_entries must be 1..5000")
        root = self._path(path)
        if not root.is_dir():
            raise ValueError("path must be a directory")
        budget, result, output_chars = self._budget(), [], 0
        for item, info, linked, level in self._walk(root, depth, budget):
            result.append({"path": str(item), "name": item.name, "depth": level,
                           "type": "link" if linked else "directory" if stat.S_ISDIR(info.st_mode) else "file",
                           "size": info.st_size})
            output_chars += len(str(item)) + len(item.name)
            if len(result) >= max_entries or output_chars >= self.MAX_OUTPUT_CHARS:
                budget["truncated"] = True
                break
        return {"path": str(root), "entries": result, "truncated": budget["truncated"], "errors": budget["errors"]}

    def make_directory(self, path):
        target = self._path(path)
        with self.commit_guard():
            target.mkdir(parents=True, exist_ok=False)
        return {"path": str(target), "created": True}

    def move_file(self, source, destination):
        src, dst = self._path(source), self._path(destination)
        if self._is_link(src) or not src.is_file():
            raise ValueError("source must be a regular non-link file")
        if os.path.lexists(dst):
            raise FileExistsError(str(dst))
        if os.name == "nt" and src.drive.casefold() == dst.drive.casefold():
            # Windows rename never overwrites.
            with self.commit_guard():
                os.rename(src, dst)
        elif src.stat().st_dev == dst.parent.stat().st_dev:
            signature = self._signature(src.stat())
            with self.commit_guard():
                os.link(src, dst)
                if signature != self._signature(src.stat()):
                    raise OSError("source changed during move; destination link was retained")
                src.unlink()
        else:
            # Cross-volume move: copy privately, publish without overwriting,
            # then remove the source only if it still matches the copied file.
            with self.commit_guard():
                fd, temporary = tempfile.mkstemp(prefix=".orcalocal-", dir=dst.parent)
            temp = Path(temporary)
            try:
                with os.fdopen(fd, "wb") as outgoing, src.open("rb") as incoming:
                    signature = self._signature(os.fstat(incoming.fileno()))
                    shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
                    outgoing.flush()
                    os.fsync(outgoing.fileno())
                    if signature != self._signature(os.fstat(incoming.fileno())):
                        raise OSError("source changed while copying")
                if signature != self._signature(src.stat()):
                    raise OSError("source changed while copying")
                shutil.copystat(src, temp)
                with self.commit_guard():
                    os.link(temp, dst)
                    if signature != self._signature(src.stat()):
                        raise OSError("source changed during move; destination copy was retained")
                    src.unlink()
            finally:
                temp.unlink(missing_ok=True)
        return {"source": str(src), "destination": str(dst), "moved": True}

    def read_image(self, path, max_size=1600):
        if type(max_size) is not int or not 1 <= max_size <= 4096:
            raise ValueError("max_size must be 1..4096")
        from PIL import Image, ImageOps, UnidentifiedImageError
        target = self._path(path)
        data, _ = self._read_bytes(target, self.MAX_IMAGE_BYTES)
        try:
            with Image.open(io.BytesIO(data)) as source:
                if source.width * source.height > 40_000_000:
                    raise ValueError("image exceeds 40 million pixel limit")
                original_size = [source.width, source.height]
                picture = ImageOps.exif_transpose(source)
                picture.thumbnail((max_size, max_size))
                picture = picture.convert("RGBA" if "A" in picture.getbands() or "transparency" in picture.info else "RGB")
                max_png_bytes = (self.MAX_IMAGE_BASE64_BYTES // 4) * 3
                while True:
                    output = io.BytesIO()
                    picture.save(output, format="PNG")
                    encoded = output.getvalue()
                    if len(encoded) <= max_png_bytes:
                        break
                    if picture.size == (1, 1):
                        raise ValueError("image cannot fit the transport output budget")
                    # Scale according to the encoded size with extra headroom.
                    # PNG compressibility changes during resampling, so verify
                    # the actual encoded bytes again rather than estimating once.
                    factor = min(0.85, 0.95 * (max_png_bytes / len(encoded)) ** 0.5)
                    resized = (max(1, int(picture.width * factor)),
                               max(1, int(picture.height * factor)))
                    picture = picture.resize(resized, Image.Resampling.LANCZOS)
                return {"path": str(target), "mimetype": "image/png", "base64": base64.b64encode(encoded).decode("ascii"),
                        "width": picture.width, "height": picture.height, "original_size": original_size}
        except (UnidentifiedImageError, Image.DecompressionBombError) as exc:
            raise ValueError("unsupported or excessively large image") from exc
