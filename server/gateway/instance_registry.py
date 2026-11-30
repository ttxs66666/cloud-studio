"""Read published, root-managed isolated studio entries without following links."""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import stat
import unicodedata

ENABLED_DIRECTORY = Path(os.environ.get("CLOUD_STUDIO_ENABLED_DIR", "/etc/cloud-studio/enabled.d"))
GATEWAY_GID = int(os.environ.get("CLOUD_STUDIO_GATEWAY_GID", "0"))
REGISTRY_INTERVAL = 2
MAX_RECORD_SIZE = 8192
RECORD_FILE = re.compile(r"(i-[a-f0-9]{24})\.json")
RECORD_FIELDS = {
    "version", "instanceId", "displayName", "passwordHash", "publicUiShell",
    "accessUpstream", "relayUpstream", "internalInvite", "internalRegistrationKey",
}
T3_RECORD_FIELDS = {
    "version", "instanceId", "displayName", "passwordHash", "origin",
    "t3Upstream", "pairUpstream", "relayUpstream", "pairKey", "internalRegistrationKey",
}


def unique_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate instance registry field")
        value[key] = item
    return value


def parse_record(filename, raw):
    entry = RECORD_FILE.fullmatch(filename)
    if entry is None or not 0 < len(raw) <= MAX_RECORD_SIZE:
        raise ValueError("Invalid instance registry record")
    record = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs)
    if not isinstance(record, dict) or type(record.get("version")) is not int:
        raise ValueError("Invalid instance registry schema")
    fields = {1: RECORD_FIELDS, 2: T3_RECORD_FIELDS}.get(record["version"])
    if (fields is None or set(record) != fields or record["instanceId"] != entry[1]
            or any(not isinstance(record[field], str) for field in fields - {"version"})):
        raise ValueError("Invalid instance registry schema")
    name = record["displayName"]
    if (not 1 <= len(name) <= 64 or name.strip() != name or unicodedata.normalize("NFC", name) != name
            or any(unicodedata.category(char).startswith("C") or char in "\u2028\u2029" for char in name)):
        raise ValueError("Invalid instance display name")
    return record


def trusted_directory(info):
    return stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022


def trusted_record(info, gateway_gid):
    gid_ok = (gateway_gid == 0) or (info.st_gid == gateway_gid)
    return (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and gid_ok
            and stat.S_IMODE(info.st_mode) in (0o600, 0o640) and info.st_nlink == 1
            and 0 < info.st_size <= MAX_RECORD_SIZE)


class InstanceRegistry:
    def __init__(self, directory=ENABLED_DIRECTORY, gateway_gid=None):
        self.directory = Path(directory)
        if gateway_gid is None:
            self.gateway_gid = GATEWAY_GID or (os.getegid() if os.name == "posix" else 0)
        else:
            self.gateway_gid = gateway_gid

    def _read(self, directory_fd, filename):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(filename, flags, dir_fd=directory_fd)
        with os.fdopen(fd, "rb") as stream:
            if not trusted_record(os.fstat(stream.fileno()), self.gateway_gid):
                raise ValueError("Untrusted instance registry record")
            return parse_record(filename, stream.read(MAX_RECORD_SIZE + 1))

    def read_all(self):
        """Return all valid published dynamic studio records keyed by instanceId."""
        if os.name != "posix" or not self.directory.is_absolute():
            return {}
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            with ExitStack() as stack:
                directory_fd = None
                for segment in self.directory.parts:
                    directory_fd = os.open(segment, flags, dir_fd=directory_fd)
                    stack.callback(os.close, directory_fd)
                    if not trusted_directory(os.fstat(directory_fd)):
                        return {}
                records = {}
                for filename in sorted(os.listdir(directory_fd)):
                    entry = RECORD_FILE.fullmatch(filename)
                    if entry is None:
                        continue
                    try:
                        records[entry[1]] = self._read(directory_fd, filename)
                    except (OSError, ValueError, RecursionError):
                        continue
                return records
        except OSError:
            return {}

    def read(self, known_instances):
        return [rec for key, rec in self.read_all().items() if key not in known_instances]
