#!/usr/bin/env python3
"""Archive explicitly sealed Omputer snapshots, never the live database.

The local private receipt is the authority for pruning. NAS filenames, timestamps,
and manifests alone never authorize deletion. Only ``run`` can prune, after every
present sealed set has passed encrypted readback and a local SQLite restore check.
"""

import argparse
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import traceback
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import PurePosixPath

BLOCK = 1024 * 1024
NOFOLLOW = os.O_NOFOLLOW | os.O_CLOEXEC
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW
MIGRATION = re.compile(
    r"migration-before-(?P<version>[A-Za-z0-9][A-Za-z0-9.+_-]*)-"
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\.sqlite\Z"
)
ID = re.compile(r"[0-9a-f]{32}\Z")
LOCAL_FILESYSTEMS = {
    "xfs", "ext4", "ext3", "ext2", "btrfs", "tmpfs", "overlay", "zfs",
    "f2fs", "reiserfs", "jfs", "ramfs", "bcachefs",
}
MANIFEST_LIMIT = 64 * 1024 * 1024
STAT_FIELDS = ("mode", "mtime_ns", "ctime_ns", "ino", "dev", "uid", "gid", "nlink")
EVENT_LOCK = threading.Lock()


class BackupError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def fail(code, message):
    raise BackupError(code, message)


def event(name, **values):
    with EVENT_LOCK:
        print(json.dumps({"event": name, **values}, sort_keys=True), flush=True)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def sha_json(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def absolute_path(value):
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value:
        fail("invalid_path", "An absolute normalized path is required")
    if value != os.path.normpath(value) or value == "/":
        fail("invalid_path", "An absolute normalized non-root path is required")
    return value


def relative_path(value):
    if not isinstance(value, str) or not value or "\x00" in value:
        fail("invalid_path", "Invalid relative archive path")
    parts = value.split("/")
    if any(p in ("", ".", "..") for p in parts) or value.startswith("/"):
        fail("invalid_path", "Unsafe relative archive path")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        fail("invalid_path", "Archive paths must be valid UTF-8")
    return parts


def underneath(path, root):
    return path == root or root == "/" or path.startswith(root + "/")


def open_dir(path, create=False):
    """Walk every component with O_NOFOLLOW; never resolve a symlink ancestor."""
    absolute_path(path)
    fd = os.open("/", DIRECTORY)
    try:
        for part in path.split("/")[1:]:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_parent(path):
    absolute_path(path)
    return open_dir(os.path.dirname(path)), os.path.basename(path)


def private_stat(st, directory=False):
    expected = stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)
    if not expected or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        fail("unsafe_control", "Private local control permissions are required")
    if not directory and st.st_nlink != 1:
        fail("unsafe_control", "Private control files must not be hardlinked")


def read_fd(fd, maximum):
    chunks = []
    count = 0
    while True:
        chunk = os.read(fd, min(BLOCK, maximum + 1 - count))
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        count += len(chunk)
        if count > maximum:
            fail("invalid_metadata", "Metadata exceeds its size bound")


def write_all(fd, data):
    view = memoryview(data)
    while view:
        count = os.write(fd, view)
        if count <= 0:
            fail("io_error", "A write did not complete")
        view = view[count:]


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            fail("invalid_metadata", "Duplicate metadata keys are forbidden")
        result[key] = value
    return result


def decode_json(data):
    try:
        return json.loads(data, object_pairs_hook=unique_object)
    except (UnicodeError, ValueError, RecursionError):
        fail("invalid_metadata", "Invalid JSON metadata")


def load_config(path):
    parent, name = open_parent(absolute_path(path))
    try:
        fd = os.open(name, os.O_RDONLY | NOFOLLOW, dir_fd=parent)
        try:
            private_stat(os.fstat(fd))
            config = decode_json(read_fd(fd, 65536))
        finally:
            os.close(fd)
    finally:
        os.close(parent)
    required = {
        "version", "mount_point", "mount_source", "remote_relative", "store_id",
        "state_dir", "update_root", "control_dir", "gpg_home", "recipient",
        "recovery_confirmed", "keep_latest",
    }
    if not isinstance(config, dict) or not required <= config.keys() or config["version"] != 1:
        fail("invalid_config", "Missing or unsupported backup configuration")
    for key in ("mount_point", "state_dir", "update_root", "control_dir", "gpg_home"):
        absolute_path(config[key])
    relative_path(config["remote_relative"])
    if not isinstance(config["mount_source"], str) or not config["mount_source"].startswith("//"):
        fail("invalid_config", "An exact CIFS mount source is required")
    try:
        if str(uuid.UUID(config["store_id"])) != config["store_id"]:
            raise ValueError()
    except (ValueError, AttributeError, TypeError):
        fail("invalid_config", "A canonical archive store UUID is required")
    if not isinstance(config["recipient"], str) or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", config["recipient"]):
        fail("invalid_config", "A full GPG recipient fingerprint is required")
    if type(config["recovery_confirmed"]) is not bool:
        fail("invalid_config", "Recovery confirmation must be boolean")
    if type(config["keep_latest"]) is not int or not 1 <= config["keep_latest"] <= 100:
        fail("invalid_config", "At least one healthy local set must be retained")
    timeout = config.get("io_timeout_seconds", 7200)
    if type(timeout) not in (int, float) or not 1 <= timeout <= 86400:
        fail("invalid_config", "Invalid I/O timeout")
    config["io_timeout_seconds"] = timeout
    roots = [config[k] for k in ("state_dir", "update_root", "control_dir", "gpg_home")]
    for index, root in enumerate(roots):
        if underneath(root, config["mount_point"]) or underneath(config["mount_point"], root):
            fail("invalid_config", "Local paths must be separate from the NAS mount")
        for other in roots[index + 1:]:
            if underneath(root, other) or underneath(other, root):
                fail("invalid_config", "Local source and control roots must be separate")
    if ("vault_root" in config) != ("vault_report_roots" in config):
        fail("invalid_config", "Vault root and allowed report roots must be configured together")
    if "vault_root" in config:
        absolute_path(config["vault_root"])
        if not isinstance(config["vault_report_roots"], list) or not config["vault_report_roots"]:
            fail("invalid_config", "Explicit local report roots are required")
        for root in config["vault_report_roots"]:
            relative_path(root)
        for root in (*roots, config["mount_point"]):
            if underneath(root, config["vault_root"]) or underneath(config["vault_root"], root):
                fail("invalid_config", "The report vault must be separate from backup and key roots")
    return config


def mount_records():
    def unescape(value):
        return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)
    records = []
    with open("/proc/self/mountinfo", encoding="utf-8") as stream:
        for line in stream:
            before, after = line.rstrip("\n").split(" - ", 1)
            left, right = before.split(), after.split()
            records.append({
                "mount_id": left[0], "major_minor": left[2],
                "root": unescape(left[3]), "point": unescape(left[4]),
                "options": left[5].split(","), "fstype": right[0],
                "mount_source": unescape(right[1]),
            })
    return records


def local_filesystem(path):
    records = [r for r in mount_records() if underneath(path, r["point"]) or r["point"] == "/"]
    record = max(records, key=lambda r: len(r["point"]))
    if record["fstype"] not in LOCAL_FILESYSTEMS:
        fail("unsafe_local_filesystem", "SQLite verification and control require a known local filesystem")


def mount_evidence(config):
    """Evidence-only seam: real callers must observe the exact mounted CIFS share."""
    fd = open_dir(config["mount_point"])
    try:
        st = os.fstat(fd)
        records = [r for r in mount_records() if r["point"] == config["mount_point"]]
        records = [r for r in records if r["fstype"] == "cifs" and r["mount_source"] == config["mount_source"]]
        if len(records) != 1:
            fail("unsafe_mount", "The exact configured CIFS share is not mounted")
        record = records[0]
        if record["major_minor"] != f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}":
            fail("unsafe_mount", "The mount device does not match mountinfo")
        if record["root"] != "/" or "rw" not in record["options"]:
            fail("unsafe_mount", "The archive share is not its expected writable root")
        return {"mount_id": record["mount_id"], "mount_source": record["mount_source"], "fstype": record["fstype"], "device": st.st_dev}
    finally:
        os.close(fd)


class RemoteStore:
    def __init__(self, config):
        self.config = config
        self.mount_fd = self.fd = None
        try:
            self.mount_fd = open_dir(config["mount_point"])
            self.evidence = mount_evidence(config)
            if self.evidence["fstype"] != "cifs" or self.evidence["mount_source"] != config["mount_source"]:
                fail("unsafe_mount", "Unexpected archive mount evidence")
            if os.fstat(self.mount_fd).st_dev != self.evidence["device"]:
                fail("unsafe_mount", "The pinned mount device changed")
            self.fd = os.dup(self.mount_fd)
            for part in relative_path(config["remote_relative"]):
                child = os.open(part, DIRECTORY, dir_fd=self.fd)
                if os.fstat(child).st_dev != self.evidence["device"]:
                    os.close(child)
                    fail("unsafe_mount", "The archive root crosses a mount boundary")
                os.close(self.fd)
                self.fd = child
            self.assert_pinned()
        except BaseException:
            self.close()
            raise

    def close(self):
        for attr in ("fd", "mount_fd"):
            fd = getattr(self, attr, None)
            if fd is not None:
                os.close(fd)
                setattr(self, attr, None)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def assert_pinned(self):
        if mount_evidence(self.config) != self.evidence:
            fail("unsafe_mount", "The archive mount changed during the operation")
        if any(os.fstat(fd).st_dev != self.evidence["device"] for fd in (self.mount_fd, self.fd)):
            fail("unsafe_mount", "The pinned archive device changed")
        # The root may have been renamed/replaced while our fd stayed alive.
        current = os.dup(self.mount_fd)
        try:
            for part in relative_path(self.config["remote_relative"]):
                child = os.open(part, DIRECTORY, dir_fd=current)
                os.close(current)
                current = child
            a, b = os.fstat(current), os.fstat(self.fd)
            if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
                fail("unsafe_mount", "The pinned archive root was replaced")
        finally:
            os.close(current)
        marker = os.open(".omputer-archive-store", os.O_RDONLY | NOFOLLOW, dir_fd=self.fd)
        try:
            st = os.fstat(marker)
            if not stat.S_ISREG(st.st_mode) or st.st_dev != self.evidence["device"]:
                fail("wrong_store", "Invalid archive store marker")
            if read_fd(marker, 128) != (self.config["store_id"] + "\n").encode():
                fail("wrong_store", "The archive store identity does not match")
        finally:
            os.close(marker)

    def open_read(self, name):
        relative_path(name)
        if "/" in name:
            fail("invalid_archive", "Archive filenames must be single components")
        self.assert_pinned()
        fd = os.open(name, os.O_RDONLY | NOFOLLOW, dir_fd=self.fd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_dev != self.evidence["device"]:
            os.close(fd)
            fail("invalid_archive", "The archive is not a regular file on the pinned share")
        return fd


class Control:
    def __init__(self, config):
        self.config = config
        self.fd = self.receipts_fd = self.lock_fd = None

    def __enter__(self):
        try:
            return self._open()
        except BaseException:
            self.__exit__()
            raise

    def _open(self):
        path = self.config["control_dir"]
        local_filesystem(os.path.dirname(path))
        self.fd = open_dir(path, create=True)
        private_stat(os.fstat(self.fd), True)
        local_filesystem(path)
        for name in ("receipts", "work"):
            try:
                os.mkdir(name, 0o700, dir_fd=self.fd)
            except FileExistsError:
                pass
            child = os.open(name, DIRECTORY, dir_fd=self.fd)
            try:
                private_stat(os.fstat(child), True)
            finally:
                os.close(child)
        self.receipts_fd = os.open("receipts", DIRECTORY, dir_fd=self.fd)
        self.lock_fd = os.open("archiver.lock", os.O_CREAT | os.O_RDWR | NOFOLLOW, 0o600, dir_fd=self.fd)
        private_stat(os.fstat(self.lock_fd))
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail("busy", "Another archiver operation holds the local lock")
        return self

    def __exit__(self, *args):
        for attr in ("lock_fd", "receipts_fd", "fd"):
            fd = getattr(self, attr)
            if fd is not None:
                os.close(fd)
                setattr(self, attr, None)

    def atomic(self, name, value, receipt=False):
        directory = self.receipts_fd if receipt else self.fd
        temporary = ".tmp-" + uuid.uuid4().hex
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600, dir_fd=directory)
        try:
            write_all(fd, canonical(value) + b"\n")
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)

    def save(self, receipt):
        self.atomic(receipt["id"] + ".json", receipt, receipt=True)

    def read(self, name, receipt=False):
        directory = self.receipts_fd if receipt else self.fd
        fd = os.open(name, os.O_RDONLY | NOFOLLOW, dir_fd=directory)
        try:
            private_stat(os.fstat(fd))
            return decode_json(read_fd(fd, MANIFEST_LIMIT + 65536))
        finally:
            os.close(fd)

    def receipts(self):
        result = []
        for name in sorted(os.listdir(self.receipts_fd)):
            if name.startswith(".tmp-"):
                continue
            if not re.fullmatch(r"[0-9a-f]{32}\.json", name):
                fail("invalid_receipt", "An unexpected local receipt file was found")
            value = self.read(name, receipt=True)
            validate_receipt(self.config, value)
            if value["id"] + ".json" != name:
                fail("invalid_receipt", "The receipt filename does not match its identity")
            result.append(value)
        return result

    def clear_error(self):
        try:
            os.unlink("last-error.json", dir_fd=self.fd)
            os.fsync(self.fd)
        except FileNotFoundError:
            pass


def metadata(st):
    return {
        "mode": stat.S_IMODE(st.st_mode), "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns, "ino": st.st_ino, "dev": st.st_dev,
        "uid": st.st_uid, "gid": st.st_gid, "nlink": st.st_nlink,
    }


def same_stat(st, entry, ignore=()):
    return all(metadata(st)[key] == entry[key] for key in STAT_FIELDS if key not in ignore)


def source_path(config, path, kind):
    absolute_path(path)
    parent, name = os.path.split(path)
    if kind == "migration":
        if parent != config["state_dir"] or not MIGRATION.fullmatch(name):
            fail("unsafe_source", "Only exact migration snapshot files may be registered")
    elif kind == "update":
        if parent != config["update_root"] or name.startswith(".omputer-nas-prune-"):
            fail("unsafe_source", "Only immediate closed update sets may be registered")
    else:
        fail("unsafe_source", "Unsupported source kind")
    local_filesystem(parent)
    fd = open_dir(parent)
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        expected = stat.S_ISREG(st.st_mode) if kind == "migration" else stat.S_ISDIR(st.st_mode)
        if not expected or (kind == "migration" and st.st_nlink != 1):
            fail("unsafe_source", "Source links and special files are forbidden")
        if kind == "migration":
            for suffix in ("-wal", "-shm", "-journal"):
                try:
                    os.stat(name + suffix, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                fail("unsafe_source", "A standalone migration snapshot has unexpected sidecars")
    finally:
        os.close(fd)


class SourceTree:
    def __init__(self, path, kind):
        self.path, self.kind = path, kind
        self.parent = self.fd = None

    def __enter__(self):
        self.parent, self.name = open_parent(self.path)
        try:
            self.fd = os.open(self.name, DIRECTORY if self.kind == "update" else os.O_RDONLY | NOFOLLOW, dir_fd=self.parent)
            st = os.fstat(self.fd)
            if not (stat.S_ISDIR(st.st_mode) if self.kind == "update" else stat.S_ISREG(st.st_mode)):
                fail("unsafe_source", "The sealed source changed type")
            self.root = metadata(st)
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *args):
        for attr in ("fd", "parent"):
            fd = getattr(self, attr)
            if fd is not None:
                os.close(fd)
                setattr(self, attr, None)

    def open_file(self, path):
        parts = relative_path(path)
        if self.kind == "migration":
            if parts != [self.name]:
                fail("invalid_inventory", "Unexpected migration payload path")
            # Reopen rather than dup: dup would share an earlier file offset.
            return os.open(self.name, os.O_RDONLY | NOFOLLOW, dir_fd=self.parent)
        current = os.dup(self.fd)
        try:
            for part in parts[:-1]:
                child = os.open(part, DIRECTORY, dir_fd=current)
                os.close(current)
                current = child
                if os.fstat(current).st_dev != self.root["dev"]:
                    fail("unsafe_source", "Source mount boundaries are forbidden")
            return os.open(parts[-1], os.O_RDONLY | NOFOLLOW, dir_fd=current)
        finally:
            os.close(current)

    def still_named(self):
        st = os.stat(self.name, dir_fd=self.parent, follow_symlinks=False)
        if not same_stat(st, self.root):
            fail("source_changed", "The sealed source root changed")


def hash_file(fd, expected=None, progress=None):
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        fail("unsafe_source", "Source files must be regular and not hardlinked")
    if expected and (not same_stat(before, expected) or before.st_size != expected["size"]):
        fail("source_changed", "A sealed source file changed metadata")
    digest = hashlib.sha256()
    count = 0
    while True:
        chunk = os.read(fd, BLOCK)
        if not chunk:
            break
        digest.update(chunk)
        count += len(chunk)
        if progress:
            progress.add(len(chunk))
    if metadata(before) != metadata(os.fstat(fd)) or count != before.st_size:
        fail("source_changed", "A sealed source file changed while being read")
    if expected and digest.hexdigest() != expected["sha256"]:
        fail("source_changed", "A sealed source file changed content")
    return digest.hexdigest(), count


class Progress:
    def __init__(self, stage, archive_id=None):
        self.stage, self.archive_id = stage, archive_id
        self.bytes, self.files, self.last = 0, 0, time.monotonic()

    def add(self, count=0, file=False):
        self.bytes += count
        self.files += bool(file)
        if time.monotonic() - self.last >= 10:
            event("progress", stage=self.stage, id=self.archive_id, bytes=self.bytes, files=self.files)
            self.last = time.monotonic()


def inventory_source(path, kind, stage="inventory", expected_metadata=None):
    entries = []
    progress = Progress(stage)
    with SourceTree(path, kind) as tree:
        def file_entry(parent, name, relative):
            fd = os.open(name, os.O_RDONLY | NOFOLLOW, dir_fd=parent)
            try:
                st = os.fstat(fd)
                if st.st_dev != tree.root["dev"]:
                    fail("unsafe_source", "Source mount boundaries are forbidden")
                if expected_metadata is None:
                    digest, size = hash_file(fd, progress=progress)
                else:
                    expected = expected_metadata.get(relative)
                    if expected is None or expected["type"] != "file" or not stat.S_ISREG(st.st_mode) or not same_stat(st, expected) or st.st_size != expected["size"]:
                        fail("source_changed", "A sealed file changed metadata")
                    digest, size = expected["sha256"], st.st_size
                entries.append({"path": relative, "type": "file", "size": size, "sha256": digest, **metadata(st)})
                progress.add(file=True)
            finally:
                os.close(fd)

        def walk(fd, prefix):
            before = metadata(os.fstat(fd))
            for name in sorted(os.listdir(fd)):
                relative = prefix + name
                relative_path(relative)
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if st.st_dev != tree.root["dev"]:
                    fail("unsafe_source", "Source mount boundaries are forbidden")
                if stat.S_ISDIR(st.st_mode):
                    child = os.open(name, DIRECTORY, dir_fd=fd)
                    try:
                        if metadata(os.fstat(child)) != metadata(st):
                            fail("source_changed", "A source directory changed while being opened")
                        entries.append({"path": relative, "type": "directory", "size": 0, "sha256": "", **metadata(st)})
                        walk(child, relative + "/")
                    finally:
                        os.close(child)
                elif stat.S_ISREG(st.st_mode):
                    file_entry(fd, name, relative)
                else:
                    fail("unsafe_source", "Source symlinks and special entries are forbidden")
            if before != metadata(os.fstat(fd)):
                fail("source_changed", "A source directory changed during inventory")

        if kind == "migration":
            file_entry(tree.parent, tree.name, tree.name)
        else:
            walk(tree.fd, "")
        tree.still_named()
        return {"root": tree.root, "inventory": sorted(entries, key=lambda e: e["path"])}


def validate_inventory(inventory, root, kind):
    if not isinstance(inventory, list) or not isinstance(root, dict) or not all(k in root for k in STAT_FIELDS):
        fail("invalid_inventory", "Invalid snapshot inventory")
    seen = {}
    for item in inventory:
        if not isinstance(item, dict) or not all(k in item for k in ("path", "type", "size", "sha256", *STAT_FIELDS)):
            fail("invalid_inventory", "Incomplete inventory entry")
        relative_path(item["path"])
        if item["path"] in seen or item["type"] not in ("file", "directory"):
            fail("invalid_inventory", "Duplicate or unsupported inventory entry")
        if any(type(item[k]) is not int or item[k] < 0 for k in ("size", "mode", "ino", "dev", "uid", "gid", "nlink")):
            fail("invalid_inventory", "Invalid numeric inventory metadata")
        if any(type(item[k]) is not int for k in ("mtime_ns", "ctime_ns")) or item["mode"] > 0o7777:
            fail("invalid_inventory", "Invalid inventory timestamps or permissions")
        if item["type"] == "file":
            if not isinstance(item["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) or item["nlink"] != 1:
                fail("invalid_inventory", "Invalid file digest or link count")
        elif item["size"] != 0 or item["sha256"] != "":
            fail("invalid_inventory", "Invalid directory inventory")
        seen[item["path"]] = item["type"]
    for name in seen:
        for parent in PurePosixPath(name).parents:
            if str(parent) != "." and seen.get(str(parent)) != "directory":
                fail("invalid_inventory", "Inventory parents must be explicit directories")
    if kind == "migration" and (len(inventory) != 1 or inventory[0]["type"] != "file"):
        fail("invalid_inventory", "Migration inventories must contain one snapshot")
    if kind not in ("migration", "update"):
        fail("invalid_inventory", "Unsupported snapshot kind")


def inventory_digest(receipt):
    return sha_json({"root": receipt["root"], "inventory": receipt["inventory"]})


def manifest_for(receipt):
    return {k: receipt[k] for k in ("version", "id", "kind", "root", "inventory", "inventory_sha256")}


def validate_manifest(value):
    if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("id"), str) or not ID.fullmatch(value["id"]):
        fail("invalid_manifest", "Invalid archive manifest identity")
    if not all(k in value for k in ("kind", "root", "inventory", "inventory_sha256")):
        fail("invalid_manifest", "Incomplete archive manifest")
    validate_inventory(value["inventory"], value["root"], value["kind"])
    if inventory_digest(value) != value["inventory_sha256"]:
        fail("invalid_manifest", "The archive inventory digest is invalid")


def validate_receipt(config, value):
    validate_manifest(value)
    path, kind = value.get("source"), value["kind"]
    absolute_path(path)
    parent, name = os.path.split(path)
    if (kind == "migration" and (parent != config["state_dir"] or not MIGRATION.fullmatch(name))) or (kind == "update" and (parent != config["update_root"] or name.startswith(".omputer-nas-prune-"))):
        fail("invalid_receipt", "Receipt source lies outside the authorized snapshot roots")
    if kind == "migration" and value["inventory"][0]["path"] != name:
        fail("invalid_receipt", "Migration receipt payload name is invalid")
    if value.get("status") not in ("registered", "archived", "quarantining", "quarantined", "pruned", "superseded"):
        fail("invalid_receipt", "Unsupported local receipt status")
    if type(value.get("registered_ns")) is not int or type(value.get("auto_registered")) is not bool:
        fail("invalid_receipt", "Invalid registration evidence")
    if value["auto_registered"]:
        evidence = value.get("completion_evidence", {})
        match = MIGRATION.fullmatch(name)
        if kind != "migration" or evidence.get("version") != match["version"] or type(evidence.get("marker_mtime_ns")) is not int or evidence["marker_mtime_ns"] < value["root"]["mtime_ns"]:
            fail("invalid_receipt", "Invalid persisted migration completion evidence")
    if value["status"] in ("archived", "quarantining", "quarantined", "pruned"):
        archive = value.get("archive", {})
        if archive.get("name") != value["id"] + ".tar.zst.gpg" or not isinstance(archive.get("cipher_sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", archive["cipher_sha256"]) or type(archive.get("cipher_size")) is not int or archive["cipher_size"] <= 0:
            fail("invalid_receipt", "Invalid verified ciphertext receipt")
    if value["status"] in ("quarantining", "quarantined", "pruned"):
        if value.get("quarantine", {}).get("path") != os.path.join(parent, ".omputer-nas-prune-" + value["id"]):
            fail("invalid_receipt", "Invalid local quarantine receipt")
    if "superseded_by" in value and not ID.fullmatch(value["superseded_by"]):
        fail("invalid_receipt", "Invalid replacement receipt identity")


def assert_source(config, receipt):
    source_path(config, receipt["source"], receipt["kind"])
    observed = inventory_source(receipt["source"], receipt["kind"], "source-recheck")
    if observed["root"] != receipt["root"] or observed["inventory"] != receipt["inventory"]:
        fail("source_changed", "The sealed source no longer matches registration")
    # A trusted seal survives later upgrades: today's marker need not describe
    # an older immutable snapshot. Completion evidence was persisted at sealing.


def migration_evidence(config, path):
    match = MIGRATION.fullmatch(os.path.basename(path))
    if not match:
        return None
    directory = open_dir(config["state_dir"])
    try:
        try:
            snapshot = os.stat(os.path.basename(path), dir_fd=directory, follow_symlinks=False)
            fd = os.open("database-version", os.O_RDONLY | NOFOLLOW, dir_fd=directory)
        except FileNotFoundError:
            return None
        except OSError as error:
            if error.errno == errno.ELOOP:
                return None
            raise
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or not stat.S_ISREG(snapshot.st_mode) or before.st_mtime_ns < snapshot.st_mtime_ns:
                return None
            content = read_fd(fd, 4096)
            if content != match["version"].encode() or metadata(before) != metadata(os.fstat(fd)):
                return None
            return {"version": match["version"], "marker_mtime_ns": before.st_mtime_ns, "marker_ino": before.st_ino, "marker_dev": before.st_dev, "marker_ctime_ns": before.st_ctime_ns}
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def migration_complete(config, path):
    return migration_evidence(config, path) is not None


def active_receipts(receipts):
    latest = {}
    for receipt in receipts:
        if receipt["status"] in ("pruned", "superseded") or receipt.get("superseded_by"):
            continue
        previous = latest.get(receipt["source"])
        if previous is None or (receipt["registered_ns"], receipt["id"]) > (previous["registered_ns"], previous["id"]):
            latest[receipt["source"]] = receipt
    return list(latest.values())


def register(config, control, path, kind, automatic=False):
    source_path(config, path, kind)
    completion = migration_evidence(config, path) if automatic else None
    if automatic and completion is None:
        fail("incomplete_migration", "The migration has no matching completion marker")
    observed = inventory_source(path, kind, "registration")
    receipts = control.receipts()
    for previous in receipts:
        if previous["source"] == path and previous["kind"] == kind and previous["status"] not in ("pruned", "superseded") and previous["root"] == observed["root"] and previous["inventory"] == observed["inventory"]:
            event("registered", id=previous["id"], kind=kind, bytes=source_bytes(previous), unchanged=True)
            return previous
    if any(r["source"] == path and r["status"] in ("quarantining", "quarantined") for r in receipts):
        fail("pending_quarantine", "A prior pruning transaction requires recovery")
    if any(r["source"] == path and r["status"] not in ("pruned", "superseded") and not r.get("superseded_by") for r in receipts):
        fail("source_changed", "A previously sealed path changed; use a new immutable snapshot path")
    receipt = {
        "version": 1, "id": uuid.uuid4().hex, "kind": kind, "source": path,
        "status": "registered", "registered_ns": time.time_ns(),
        "auto_registered": automatic, **observed,
    }
    if automatic:
        receipt["completion_evidence"] = completion
    receipt["inventory_sha256"] = inventory_digest(receipt)
    validate_receipt(config, receipt)
    # A marker must still describe the same completed snapshot after hashing.
    if automatic and migration_evidence(config, path) != completion:
        fail("incomplete_migration", "Migration evidence changed during registration")
    control.save(receipt)
    event("registered", id=receipt["id"], kind=kind, bytes=source_bytes(receipt), unchanged=False)
    return receipt


def source_bytes(receipt):
    return sum(item["size"] for item in receipt["inventory"] if item["type"] == "file")


def scan_unregistered(config, receipts):
    known = {r["source"] for r in active_receipts(receipts)}
    migrations, updates = [], []
    for root, kind, result in ((config["state_dir"], "migration", migrations), (config["update_root"], "update", updates)):
        fd = open_dir(root)
        try:
            for name in sorted(os.listdir(fd)):
                if kind == "migration" and not MIGRATION.fullmatch(name):
                    continue
                if kind == "update" and name.startswith(".omputer-nas-prune-"):
                    continue
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if kind == "update" and not stat.S_ISDIR(st.st_mode):
                    # A symlink could conceal a finished set; report it rather than ignore it.
                    if stat.S_ISLNK(st.st_mode):
                        fail("unsafe_source", "Update-root symlinks are forbidden")
                    continue
                path = os.path.join(root, name)
                if path not in known:
                    result.append(path)
        finally:
            os.close(fd)
    return migrations, updates


class Deadline:
    def __init__(self, seconds):
        self.end = time.monotonic() + seconds

    def remaining(self):
        left = self.end - time.monotonic()
        if left <= 0:
            fail("timeout", "The configured operation timeout was reached")
        return left


@contextlib.contextmanager
def operation_timeout(seconds):
    deadline = Deadline(seconds)
    if threading.current_thread() is not threading.main_thread():
        fail("invalid_invocation", "The CLI must run on the main thread for bounded I/O")
    def timed_out(signum, frame):
        fail("timeout", "The configured operation timeout was reached")
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, timed_out)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    started = time.monotonic()
    try:
        yield deadline
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, max(0.001, previous_timer[0] - (time.monotonic() - started)), previous_timer[1])


def ensure_space(fd, needed, where):
    available = os.fstatvfs(fd)
    if available.f_bavail * available.f_frsize < needed:
        fail("insufficient_space", "Insufficient free space for " + where)


def local_space(fd, receipt):
    sidecars = sum(e["size"] for e in receipt["inventory"] if e["type"] == "file" and e["path"].endswith(("-wal", "-shm", "-journal")))
    ensure_space(fd, source_bytes(receipt) + sidecars + 64 * BLOCK, "private restore verification")


def kill_processes(processes):
    for process in processes:
        if process.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
    for process in processes:
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)


def gpg_command(config):
    return ["gpg", "--homedir", config["gpg_home"], "--batch", "--no-tty", "--pinentry-mode", "loopback"]


def validate_gpg_home(config):
    local_filesystem(config["gpg_home"])
    fd = open_dir(config["gpg_home"])
    try:
        private_stat(os.fstat(fd), True)
    finally:
        os.close(fd)


class HashingReader:
    def __init__(self, fd, expected, progress):
        self.fd, self.expected, self.progress = fd, expected, progress
        self.digest, self.count = hashlib.sha256(), 0
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not same_stat(st, expected) or st.st_size != expected["size"]:
            fail("source_changed", "A payload file changed before encryption")

    def read(self, size=-1):
        if size < 0:
            size = BLOCK
        chunk = os.read(self.fd, min(size, BLOCK))
        self.digest.update(chunk)
        self.count += len(chunk)
        self.progress.add(len(chunk))
        return chunk

    def verify(self):
        if self.count != self.expected["size"] or self.digest.hexdigest() != self.expected["sha256"] or not same_stat(os.fstat(self.fd), self.expected):
            fail("source_changed", "A payload file changed while being encrypted")
        self.progress.add(file=True)


def write_tar(stream, receipt):
    manifest = canonical(manifest_for(receipt))
    if len(manifest) > MANIFEST_LIMIT:
        fail("invalid_manifest", "The snapshot manifest exceeds its size bound")
    progress = Progress("encrypting", receipt["id"])
    with SourceTree(receipt["source"], receipt["kind"]) as tree:
        if tree.root != receipt["root"]:
            fail("source_changed", "The source root changed before encryption")
        with tarfile.open(fileobj=stream, mode="w|", format=tarfile.PAX_FORMAT) as archive:
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mode = len(manifest), 0o600
            archive.addfile(info, io.BytesIO(manifest))
            for entry in receipt["inventory"]:
                info = tarfile.TarInfo("payload/" + entry["path"])
                info.mode, info.mtime = entry["mode"] & 0o777, entry["mtime_ns"] // 1000000000
                info.uid = info.gid = 0
                if entry["type"] == "directory":
                    info.type = tarfile.DIRTYPE
                    archive.addfile(info)
                else:
                    info.size = entry["size"]
                    fd = tree.open_file(entry["path"])
                    try:
                        reader = HashingReader(fd, entry, progress)
                        archive.addfile(info, reader)
                        reader.verify()
                    finally:
                        os.close(fd)
        tree.still_named()


def encrypt_to_remote(config, store, receipt, partial, deadline, signed=False):
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600, dir_fd=store.fd)
    processes, errors = [], []
    worker = None
    try:
        with tempfile.TemporaryFile() as diagnostics:
            compressor = subprocess.Popen(["zstd", "-q", "-T1", "-3", "-c"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics, start_new_session=True)
            processes.append(compressor)
            command = gpg_command(config) + ["--trust-model", "always", "--recipient", config["recipient"], "--compress-algo", "none"]
            if signed:
                command += ["--local-user", config["recipient"], "--sign"]
            encryptor = subprocess.Popen(command + ["--encrypt"], stdin=compressor.stdout, stdout=subprocess.PIPE, stderr=diagnostics, start_new_session=True)
            processes.append(encryptor)
            compressor.stdout.close()
            def produce():
                try:
                    write_tar(compressor.stdin, receipt)
                except BaseException as error:
                    errors.append(error)
                finally:
                    with contextlib.suppress(OSError):
                        compressor.stdin.close()
            worker = threading.Thread(target=produce, daemon=True)
            worker.start()
            digest, size = hashlib.sha256(), 0
            progress = Progress("ciphertext-transfer", receipt["id"])
            # Keep one bounded, resident buffer across writes. Legacy CIFS
            # mounts negotiate 64 KiB writes and can fault on larger requests.
            buffer = bytearray(65536)
            view = memoryview(buffer)
            while True:
                deadline.remaining()
                count = encryptor.stdout.readinto(buffer)
                if not count:
                    break
                chunk = view[:count]
                write_all(fd, chunk)
                digest.update(chunk)
                size += count
                progress.add(count)
            encryptor.stdout.close()
            for process in processes:
                if process.wait(timeout=deadline.remaining()) != 0:
                    fail("encryption_failed", "The compression or encryption subprocess failed")
            worker.join(timeout=deadline.remaining())
            if worker.is_alive():
                fail("timeout", "The source encryption worker did not finish")
            if errors:
                raise errors[0]
            if size == 0:
                fail("encryption_failed", "The encrypted archive is empty")
            os.fsync(fd)
            store.assert_pinned()
            return {"name": receipt["id"] + ".tar.zst.gpg", "cipher_sha256": digest.hexdigest(), "cipher_size": size}
    finally:
        kill_processes(processes)
        if worker:
            worker.join(timeout=5)
        os.close(fd)


def safe_extract(stream, destination, expected_manifest=None):
    """Extract exactly the bounded manifest, never tar paths, links, or devices."""
    directory = open_dir(absolute_path(destination))
    try:
        private_stat(os.fstat(directory), True)
        if os.listdir(directory):
            fail("unsafe_restore", "Restore extraction requires an empty private directory")
        with tarfile.open(fileobj=stream, mode="r|") as archive:
            first = archive.next()
            if first is None or first.name != "manifest.json" or not first.isreg() or not 0 < first.size <= MANIFEST_LIMIT or first.linkname:
                fail("invalid_manifest", "The first archive member must be its bounded manifest")
            manifest = decode_json(archive.extractfile(first).read(MANIFEST_LIMIT + 1))
            validate_manifest(manifest)
            if expected_manifest is not None and manifest != expected_manifest:
                fail("invalid_manifest", "The encrypted manifest differs from its trusted local receipt")
            expected = {entry["path"]: entry for entry in manifest["inventory"]}
            seen = set()
            # Make directories from the validated manifest, not from arbitrary tar headers.
            for path, entry in sorted(expected.items(), key=lambda pair: (pair[0].count("/"), pair[0])):
                if entry["type"] == "directory":
                    parent, name = extraction_parent(directory, path)
                    try:
                        os.mkdir(name, 0o700, dir_fd=parent)
                    finally:
                        os.close(parent)
            progress = Progress("local-extraction", manifest["id"])
            while True:
                member = archive.next()
                if member is None:
                    break
                if not member.name.startswith("payload/"):
                    fail("unsafe_archive", "An unexpected archive member was found")
                path = member.name[len("payload/"):]
                relative_path(path)
                entry = expected.get(path)
                if entry is None or path in seen or member.linkname or member.issym() or member.islnk():
                    fail("unsafe_archive", "An unknown, duplicate, or linked archive member was found")
                seen.add(path)
                if entry["type"] == "directory":
                    if not member.isdir() or member.size != 0:
                        fail("unsafe_archive", "An archive directory has the wrong type")
                    continue
                if not member.isreg() or member.size != entry["size"]:
                    fail("unsafe_archive", "An archive file has the wrong type or size")
                parent, name = extraction_parent(directory, path)
                try:
                    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600, dir_fd=parent)
                    try:
                        source, digest, size = archive.extractfile(member), hashlib.sha256(), 0
                        while True:
                            chunk = source.read(BLOCK)
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > entry["size"]:
                                fail("unsafe_archive", "An archive file exceeded its size bound")
                            write_all(fd, chunk)
                            digest.update(chunk)
                            progress.add(len(chunk))
                        if size != entry["size"] or digest.hexdigest() != entry["sha256"]:
                            fail("archive_corrupt", "A restored file failed its SHA256 check")
                        # Keep extracted content private until all verification is done.
                        os.utime(fd, ns=(entry["mtime_ns"], entry["mtime_ns"]))
                        os.fsync(fd)
                        progress.add(file=True)
                    finally:
                        os.close(fd)
                finally:
                    os.close(parent)
            if seen != expected.keys():
                fail("archive_corrupt", "The archive is missing manifest entries")
            os.fsync(directory)
            return manifest
    finally:
        os.close(directory)


def extraction_parent(root_fd, path):
    parts = relative_path(path)
    parent = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            child = os.open(part, DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        return parent, parts[-1]
    except BaseException:
        os.close(parent)
        raise


def quick_check(destination, manifest, deadline, scratch_parent):
    files = {item["path"]: item for item in manifest["inventory"] if item["type"] == "file"}
    databases = []
    root = open_dir(destination)
    try:
        for path in files:
            parent, name = extraction_parent(root, path)
            try:
                fd = os.open(name, os.O_RDONLY | NOFOLLOW, dir_fd=parent)
                try:
                    header = os.read(fd, 16)
                finally:
                    os.close(fd)
            finally:
                os.close(parent)
            if header == b"SQLite format 3\x00" or path.lower().endswith((".sqlite", ".sqlite3", ".db")):
                databases.append(path)
        if not databases:
            fail("sqlite_check_failed", "A healthy snapshot must contain a SQLite database")
        with tempfile.TemporaryDirectory(prefix="sqlite-check-", dir=scratch_parent) as scratch:
            for index, path in enumerate(databases):
                deadline.remaining()
                check_dir = os.path.join(scratch, str(index))
                os.mkdir(check_dir, 0o700)
                check_path = os.path.join(check_dir, os.path.basename(path))
                # Read-only main DB + copied WAL/SHM: SQLite cannot mutate the payload.
                os.link(os.path.join(destination, path), check_path, follow_symlinks=False)
                for suffix in ("-wal", "-shm", "-journal"):
                    if path + suffix in files:
                        shutil.copyfile(os.path.join(destination, path + suffix), check_path + suffix, follow_symlinks=False)
                        os.chmod(check_path + suffix, 0o600)
                uri = "file:" + urllib.parse.quote(check_path, safe="/") + "?mode=ro"
                try:
                    connection = sqlite3.connect(uri, uri=True, timeout=1)
                    try:
                        connection.execute("PRAGMA query_only=ON")
                        connection.execute("PRAGMA mmap_size=0")
                        connection.execute("PRAGMA cache_size=-4096")
                        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline.end), 10000)
                        rows = 0
                        for row in connection.execute("PRAGMA quick_check"):
                            deadline.remaining()
                            rows += 1
                            if row != ("ok",) or rows != 1:
                                fail("sqlite_check_failed", "A restored SQLite database failed quick_check")
                        if rows != 1:
                            fail("sqlite_check_failed", "SQLite quick_check returned no success result")
                    finally:
                        connection.close()
                except sqlite3.Error:
                    fail("sqlite_check_failed", "A restored SQLite database could not pass quick_check")
                event("progress", stage="sqlite-verified", id=manifest["id"], files=index + 1, bytes=files[path]["size"])
    finally:
        os.close(root)


def decrypt_verify(config, store, receipt, name, archive, destination, deadline, check_sqlite=True, require_signature=False):
    fd = store.open_read(name)
    processes, errors, result = [], [], {}
    worker = None
    try:
        before = os.fstat(fd)
        if before.st_size != archive["cipher_size"]:
            fail("archive_corrupt", "The ciphertext size differs from its verified receipt")
        with tempfile.TemporaryFile() as diagnostics, tempfile.TemporaryFile() as gpg_status:
            command = gpg_command(config) + ["--status-fd", str(gpg_status.fileno()), "--decrypt"]
            decryptor = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics, pass_fds=(gpg_status.fileno(),), start_new_session=True)
            processes.append(decryptor)
            decompressor = subprocess.Popen(["zstd", "-q", "-d", "-c"], stdin=decryptor.stdout, stdout=subprocess.PIPE, stderr=diagnostics, start_new_session=True)
            processes.append(decompressor)
            decryptor.stdout.close()
            def feed():
                try:
                    digest, size = hashlib.sha256(), 0
                    progress = Progress("encrypted-readback", receipt["id"])
                    while True:
                        chunk = os.read(fd, BLOCK)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > archive["cipher_size"]:
                            fail("archive_corrupt", "Ciphertext exceeded its trusted size bound")
                        digest.update(chunk)
                        decryptor.stdin.write(chunk)
                        progress.add(len(chunk))
                    decryptor.stdin.flush()
                    result.update(size=size, digest=digest.hexdigest())
                except BaseException as error:
                    errors.append(error)
                finally:
                    with contextlib.suppress(OSError):
                        decryptor.stdin.close()
            worker = threading.Thread(target=feed, daemon=True)
            worker.start()
            manifest = safe_extract(decompressor.stdout, destination, manifest_for(receipt))
            # Tar EOF is not encrypted EOF: drain to obtain GPG's authentication verdict.
            while decompressor.stdout.read(BLOCK):
                deadline.remaining()
            decompressor.stdout.close()
            for process in processes:
                if process.wait(timeout=deadline.remaining()) != 0:
                    fail("decryption_failed", "Archive decryption, authentication, or decompression failed")
            if require_signature:
                gpg_status.seek(0)
                lines = read_fd(gpg_status.fileno(), 65536).decode("ascii", errors="replace").splitlines()
                signatures = [line.split() for line in lines if line.startswith("[GNUPG:] VALIDSIG ")]
                fingerprint = config["recipient"].upper()
                if not any(len(parts) >= 12 and (parts[2].upper() == fingerprint or parts[-1].upper() == fingerprint) for parts in signatures):
                    fail("invalid_signature", "The recovery kit lacks a valid signature from its dedicated recovery key")
            worker.join(timeout=deadline.remaining())
            if worker.is_alive():
                fail("timeout", "The encrypted readback worker did not finish")
            if errors:
                raise errors[0]
            after = os.fstat(fd)
            if result.get("size") != archive["cipher_size"] or result.get("digest") != archive["cipher_sha256"] or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                fail("archive_corrupt", "The full ciphertext readback failed its SHA256 or stability check")
            store.assert_pinned()
            if check_sqlite:
                quick_check(destination, manifest, deadline, os.path.dirname(destination))
            return manifest
    finally:
        kill_processes(processes)
        if worker:
            worker.join(timeout=5)
        os.close(fd)


RECOVERY_INSTRUCTIONS = """OMPUTER ENCRYPTED NAS RECOVERY KIT (version 1)

Never execute a helper from the NAS until this kit's GPG signature is verified
against the independently recovered dedicated recovery key fingerprint.
On clean local Linux install Python 3, GnuPG and zstd. Use a private local
directory (0700); never run SQLite or extraction directly on the NAS.

1. Import the passphrase-protected recovery key into a new private GPG home using
   the independently saved recovery code. Never place the code in command-line
   arguments, shell history, reports or the NAS. Compare the recovered full
   primary key fingerprint with the independently saved fingerprint record.
2. Copy a completed recovery-*.tar.zst.gpg kit to local storage. GPG decrypt into
   local kit.tar.zst, capturing --status-fd output separately. Require exit status
   0, DECRYPTION_OKAY and VALIDSIG whose signing or primary fingerprint equals the
   independently recovered fingerprint. BADMDC, BADSIG, ERRSIG or nonzero status
   means stop. Never treat a .partial file as complete.
3. Run zstd -d on authenticated kit.tar.zst; require exit status 0. Inspect tar -tf
   locally. Every member must be manifest.json or a relative payload/ member (no
   '..', links or special files). Extract into a new private local directory.
   The authenticated payload includes config.json, receipts/*.json,
   omputer_nas_backup.py, omputer_vault_feed.py and this RECOVERY.txt.
4. Put receipts/*.json in a new private local control directory's receipts/
   (directories0700, files0600). Preserve original receipts. Edit config.json0600:
   control_dir=new control directory; gpg_home=recovered key home;
   mount_point/mount_source=exact mounted archive share; state_dir/update_root=
   separate local paths. Preserve store_id, remote_relative and recipient. Keep
   recovery_confirmed=false until an independent restored DB is verified.
5. Run python3 omputer_nas_backup.py --config /ABSOLUTE/config.json restore ID
   --destination /ABSOLUTE/NEW-LOCAL-DIRECTORY (one command). The CLI authenticates
   and hashes complete ciphertext against the receipt, checks the manifest and
   every extracted file, then SQLite quick_checks databases with copied WAL/SHM
   before publishing the new local directory. It never overwrites destinations
   or the active DB.

Kits precede source pruning: a receipt can say 'archived' although its SSD source
was later pruned. This is expected; restore does not require the original source.
Keep older kits. No catalog is a reason to delete previous recovery material.
"""


def recovery_payload(config, control):
    recovered_config = dict(config)
    recovered_config["recovery_confirmed"] = False
    payload = {
        "config.json": canonical(recovered_config) + b"\n",
        "RECOVERY.txt": RECOVERY_INSTRUCTIONS.encode(),
    }
    for name in ("omputer_nas_backup.py", "omputer_vault_feed.py"):
        source = os.path.join(os.path.dirname(os.path.realpath(__file__)), name)
        source_fd = os.open(source, os.O_RDONLY | NOFOLLOW)
        try:
            if not stat.S_ISREG(os.fstat(source_fd).st_mode):
                fail("unsafe_helper", "Recovery helpers must be regular local files")
            payload[name] = read_fd(source_fd, 4 * BLOCK)
        finally:
            os.close(source_fd)
    for receipt in control.receipts():
        recovered = dict(receipt)
        if receipt["status"] in ("archived", "quarantining", "quarantined", "pruned"):
            # The pre-prune catalog stays current after a completed deletion.
            # Restores authorize archived receipts even when sources are absent.
            recovered["status"] = "archived"
            recovered.pop("quarantine", None)
            recovered.pop("pruned_ns", None)
        payload["receipts/" + receipt["id"] + ".json"] = canonical(recovered) + b"\n"
    return payload


def publish_recovery_kit(config, control, store, deadline):
    """A small signed catalog makes receipt-authorized restore survive SSD loss."""
    payload = recovery_payload(config, control)
    catalog = sha_json({name: hashlib.sha256(data).hexdigest() for name, data in payload.items()})
    try:
        cached = control.read("recovery-kit.json")
    except FileNotFoundError:
        cached = None
    work = os.path.join(config["control_dir"], "work")
    if cached and cached.get("catalog_sha256") == catalog:
        manifest = cached.get("manifest")
        validate_manifest(manifest)
        if cached.get("archive", {}).get("name") != "recovery-" + manifest["id"] + ".tar.zst.gpg":
            fail("invalid_recovery_kit", "The cached recovery kit has an invalid identity")
        with tempfile.TemporaryDirectory(prefix="kit-check-", dir=work) as destination:
            decrypt_verify(config, store, manifest, cached["archive"]["name"], cached["archive"], destination, deadline, check_sqlite=False, require_signature=True)
        event("recovery-kit-verified", id=manifest["id"], bytes=cached["archive"]["cipher_size"], unchanged=True)
        return
    with tempfile.TemporaryDirectory(prefix="kit-build-", dir=work) as source:
        os.mkdir(os.path.join(source, "receipts"), 0o700)
        for name, data in payload.items():
            fd = os.open(os.path.join(source, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600)
            try:
                write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
        kit = {"version": 1, "id": uuid.uuid4().hex, "kind": "update", "source": source, **inventory_source(source, "update", "recovery-kit-inventory")}
        kit["inventory_sha256"] = inventory_digest(kit)
        manifest = manifest_for(kit)
        ensure_space(store.fd, source_bytes(kit) + 8 * BLOCK, "encrypted recovery kit")
        final = "recovery-" + kit["id"] + ".tar.zst.gpg"
        partial = "." + final + "." + uuid.uuid4().hex + ".partial"
        archive = encrypt_to_remote(config, store, kit, partial, deadline, signed=True)
        archive["name"] = final
        with tempfile.TemporaryDirectory(prefix="kit-check-", dir=work) as destination:
            decrypt_verify(config, store, kit, partial, archive, destination, deadline, check_sqlite=False, require_signature=True)
        store.assert_pinned()
        rename_noreplace(store.fd, partial, store.fd, final)
        os.fsync(store.fd)
        store.assert_pinned()
        control.atomic("recovery-kit.json", {"version": 1, "catalog_sha256": catalog, "manifest": manifest, "archive": archive, "verified_ns": time.time_ns()})
        event("recovery-kit-verified", id=kit["id"], bytes=archive["cipher_size"], unchanged=False)


def rename_noreplace(source_fd, source, destination_fd, destination):
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        function = libc.renameat2
    except AttributeError:
        fail("unsupported_platform", "Atomic no-overwrite renameat2 is required")
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    if function(source_fd, os.fsencode(source), destination_fd, os.fsencode(destination), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def archive_one(config, control, store, receipt, deadline):
    assert_source(config, receipt)
    local_space(control.fd, receipt)
    with tempfile.TemporaryDirectory(prefix="verify-", dir=os.path.join(config["control_dir"], "work")) as destination:
        if receipt["status"] == "archived":
            decrypt_verify(config, store, receipt, receipt["archive"]["name"], receipt["archive"], destination, deadline)
        else:
            final = receipt["id"] + ".tar.zst.gpg"
            try:
                os.stat(final, dir_fd=store.fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                # A crash can leave a final before its receipt. Never overwrite it.
                # It is safe to adopt only after a new full authenticated restore.
                fd = store.open_read(final)
                try:
                    digest, size = hashlib.sha256(), 0
                    while True:
                        deadline.remaining()
                        chunk = os.read(fd, BLOCK)
                        if not chunk:
                            break
                        digest.update(chunk)
                        size += len(chunk)
                    archive = {"name": final, "cipher_sha256": digest.hexdigest(), "cipher_size": size}
                finally:
                    os.close(fd)
                decrypt_verify(config, store, receipt, final, archive, destination, deadline)
                receipt.update(status="archived", archive=archive, verified_ns=time.time_ns())
                control.save(receipt)
                event("archived", id=receipt["id"], bytes=archive["cipher_size"], adopted=True)
                return
            needed = source_bytes(receipt) + source_bytes(receipt) // 128 + len(receipt["inventory"]) * 8192 + 68 * BLOCK
            ensure_space(store.fd, needed, "encrypted NAS archive")
            partial = "." + receipt["id"] + "." + uuid.uuid4().hex + ".tar.zst.gpg.partial"
            archive = encrypt_to_remote(config, store, receipt, partial, deadline)
            # Any source change invalidates this attempt; partials are never accepted.
            assert_source(config, receipt)
            decrypt_verify(config, store, receipt, partial, archive, destination, deadline)
            store.assert_pinned()
            rename_noreplace(store.fd, partial, store.fd, final)
            os.fsync(store.fd)
            store.assert_pinned()
            receipt.update(status="archived", archive=archive, verified_ns=time.time_ns())
            control.save(receipt)
    event("archived", id=receipt["id"], bytes=receipt["archive"]["cipher_size"], adopted=False)


def stat_optional(parent, name):
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def quarantine_inventory(receipt):
    """Validate remaining quarantine entries; interrupted deletions may be missing."""
    path = receipt["quarantine"]["path"]
    observed = inventory_source(path, receipt["kind"], "quarantine-recheck")
    root = observed["root"]
    if any(root[k] != receipt["root"][k] for k in ("ino", "dev", "uid", "gid", "mode")):
        fail("unsafe_quarantine", "The quarantined source root was replaced")
    expected = {entry["path"]: entry for entry in receipt["inventory"]}
    for item in observed["inventory"]:
        # Migration inventory uses the quarantined basename, not the original one.
        path = receipt["inventory"][0]["path"] if receipt["kind"] == "migration" else item["path"]
        original = expected.get(path)
        if original is None or item["type"] != original["type"]:
            fail("unsafe_quarantine", "The quarantine contains an unregistered entry")
        ignored = ("mtime_ns", "ctime_ns", "nlink") if item["type"] == "directory" else (("ctime_ns",) if receipt["kind"] == "migration" else ())
        fields = ("size", "sha256", *STAT_FIELDS)
        if any(item[k] != original[k] for k in fields if k not in ignored):
            fail("source_changed", "A quarantined source changed after verification")
    return observed


def remove_quarantine(receipt):
    path = receipt["quarantine"]["path"]
    parent, name = open_parent(path)
    try:
        st = stat_optional(parent, name)
        if st is None:
            return
        observed = quarantine_inventory(receipt)
        if receipt["kind"] == "migration":
            fd = os.open(name, os.O_RDONLY | NOFOLLOW, dir_fd=parent)
            try:
                original = receipt["inventory"][0].copy()
                original["ctime_ns"] = os.fstat(fd).st_ctime_ns
                hash_file(fd, original)
                if os.stat(name, dir_fd=parent, follow_symlinks=False).st_ino != original["ino"]:
                    fail("unsafe_quarantine", "The quarantined snapshot was replaced")
                os.unlink(name, dir_fd=parent)
            finally:
                os.close(fd)
        else:
            root = os.open(name, DIRECTORY, dir_fd=parent)
            try:
                if os.fstat(root).st_ino != receipt["root"]["ino"]:
                    fail("unsafe_quarantine", "The quarantined set was replaced")
                original = {e["path"]: e for e in receipt["inventory"]}
                for item in sorted(observed["inventory"], key=lambda e: (e["path"].count("/"), e["path"]), reverse=True):
                    directory, child = extraction_parent(root, item["path"])
                    try:
                        current = os.stat(child, dir_fd=directory, follow_symlinks=False)
                        if item["type"] == "file":
                            fd = os.open(child, os.O_RDONLY | NOFOLLOW, dir_fd=directory)
                            try:
                                hash_file(fd, original[item["path"]])
                                if current.st_ino != os.fstat(fd).st_ino:
                                    fail("unsafe_quarantine", "A quarantined file was replaced")
                                os.unlink(child, dir_fd=directory)
                            finally:
                                os.close(fd)
                        else:
                            expected = original[item["path"]]
                            if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != (expected["dev"], expected["ino"]):
                                fail("unsafe_quarantine", "A quarantined directory was replaced")
                            os.rmdir(child, dir_fd=directory)
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                os.fsync(root)
            finally:
                os.close(root)
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (receipt["root"]["dev"], receipt["root"]["ino"]):
                fail("unsafe_quarantine", "The quarantine root was replaced")
            os.rmdir(name, dir_fd=parent)
        os.fsync(parent)
    finally:
        os.close(parent)


def finish_prune(control, receipt):
    remove_quarantine(receipt)
    receipt.update(status="pruned", pruned_ns=time.time_ns())
    control.save(receipt)
    event("pruned", id=receipt["id"], bytes=source_bytes(receipt))


def begin_prune(config, control, receipt):
    assert_source(config, receipt)
    parent, name = open_parent(receipt["source"])
    quarantine_name = ".omputer-nas-prune-" + receipt["id"]
    try:
        if stat_optional(parent, quarantine_name) is not None:
            fail("unsafe_quarantine", "An unexpected quarantine target already exists")
        receipt.update(status="quarantining", quarantine={"path": os.path.join(os.path.dirname(receipt["source"]), quarantine_name)})
        # Persist the intent BEFORE moving a single source entry.
        control.save(receipt)
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not same_stat(current, receipt["root"]):
            fail("source_changed", "The source changed immediately before quarantine")
        rename_noreplace(parent, name, parent, quarantine_name)
        os.fsync(parent)
        receipt["status"] = "quarantined"
        control.save(receipt)
    finally:
        os.close(parent)
    finish_prune(control, receipt)


def recover_quarantines(config, control, store, receipts, deadline):
    pending = [r for r in receipts if r["status"] in ("quarantining", "quarantined")]
    if not pending:
        return []
    if not config["recovery_confirmed"]:
        fail("recovery_not_confirmed", "Quarantine recovery requires independent key recovery confirmation")
    # Authenticate interrupted transactions now, but defer their removal until
    # every currently present candidate has also passed this run's full checks.
    for receipt in pending:
        local_space(control.fd, receipt)
        with tempfile.TemporaryDirectory(prefix="recovery-", dir=os.path.join(config["control_dir"], "work")) as destination:
            decrypt_verify(config, store, receipt, receipt["archive"]["name"], receipt["archive"], destination, deadline)
        parent, name = open_parent(receipt["source"])
        try:
            source = stat_optional(parent, name)
            quarantined = stat_optional(parent, os.path.basename(receipt["quarantine"]["path"]))
            if quarantined is not None:
                if source is not None:
                    fail("unsafe_quarantine", "A replacement source exists beside its quarantine")
                quarantine_inventory(receipt)
            elif source is not None:
                if receipt["status"] != "quarantining":
                    fail("unsafe_quarantine", "A quarantined source unexpectedly reappeared")
                assert_source(config, receipt)
        finally:
            os.close(parent)
    quarantined_pending = []
    for receipt in pending:
        parent, name = open_parent(receipt["source"])
        try:
            source = stat_optional(parent, name)
            quarantined = stat_optional(parent, os.path.basename(receipt["quarantine"]["path"]))
        finally:
            os.close(parent)
        if source is not None and quarantined is None:
            # The crash preceded rename. Rejoin normal batch/keeper selection.
            receipt["status"] = "archived"
            receipt.pop("quarantine", None)
            control.save(receipt)
        else:
            quarantined_pending.append(receipt)
    return quarantined_pending


def unchanged_run(config, control, receipts):
    current = active_receipts(receipts)
    if not current or len(current) > config["keep_latest"] or any(r["status"] != "archived" for r in current):
        return False
    migrations, updates = scan_unregistered(config, receipts)
    if migrations or updates:
        return False
    for receipt in current:
        source_path(config, receipt["source"], receipt["kind"])
        expected = {entry["path"]: entry for entry in receipt["inventory"]}
        observed = inventory_source(receipt["source"], receipt["kind"], expected_metadata=expected)
        if observed["root"] != receipt["root"] or observed["inventory"] != receipt["inventory"]:
            fail("source_changed", "A sealed source changed metadata")
    with RemoteStore(config) as store:
        store.assert_pinned()
        # No source is being removed on this path. Refresh only the small
        # authenticated recovery kit when helper/config/catalog changed.
        publish_recovery_kit(config, control, store, Deadline(config["io_timeout_seconds"]))
    event("run-complete", archived=0, kept=len(current), pruned=0, unchanged=True)
    return True


def vault_snapshot(config, control, error_code=None):
    receipts = control.receipts()
    current = active_receipts(receipts)
    migrations, updates = scan_unregistered(config, receipts)
    if error_code is None:
        try:
            error_code = control.read("last-error.json").get("code")
        except FileNotFoundError:
            pass
    return {
        "version": 1,
        "counts": {state: sum(r["status"] == state for r in receipts) for state in
                   ("registered", "archived", "quarantining", "quarantined", "pruned", "superseded")},
        "queue": {"sets": sum(r["status"] == "registered" for r in current),
                  "bytes": sum(source_bytes(r) for r in current if r["status"] == "registered")},
        "pending_unregistered": {"migration": len(migrations), "update": len(updates)},
        "recovery_confirmed": config["recovery_confirmed"],
        "archives": [{"id": r["id"], "kind": r["kind"], "status": r["status"],
                      "logical_bytes": source_bytes(r),
                      "archive_bytes": r.get("archive", {}).get("cipher_size")} for r in receipts],
        "last_error_code": error_code,
    }


def vault_feed_module():
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "omputer_vault_feed.py")
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        fail("unsafe_helper", "The vault helper must be an owned regular local file")
    spec = importlib.util.spec_from_file_location("omputer_vault_feed", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(config, control, deadline):
    validate_gpg_home(config)
    # Source roots are independently local and traversed without links.
    for key in ("state_dir", "update_root"):
        local_filesystem(config[key])
        fd = open_dir(config[key])
        os.close(fd)
    # Seal eligible completed migration snapshots locally before reporting.
    # No NAS path is opened until every required vault write has succeeded.
    migrations, _ = scan_unregistered(config, control.receipts())
    for path in migrations:
        if migration_complete(config, path):
            register(config, control, path, "migration", automatic=True)
    feed = prepared = None
    if "vault_root" in config:
        try:
            feed = vault_feed_module()
            prepared = feed.prepare(config, vault_snapshot(config, control))
        except Exception:
            fail("vault_prepare_failed", "Report preparation or vault update failed; NAS archival was not started")
        event("vault-prepared", report=prepared["report_relative"])
    try:
        archive_cycle(config, control, deadline)
    except BaseException as error:
        if prepared is not None:
            code = error.code if isinstance(error, BackupError) else "archive_failed"
            try:
                feed.finish(config, prepared, vault_snapshot(config, control, code), "failed")
            except Exception:
                event("vault-finalize-failed", outcome="failed")
        raise
    else:
        control.clear_error()
        if prepared is not None:
            try:
                feed.finish(config, prepared, vault_snapshot(config, control), "success")
            except Exception:
                fail("vault_finalize_failed", "Archival finished but its vault outcome could not be recorded")
            event("vault-finished", report=prepared["report_relative"], outcome="success")


def archive_cycle(config, control, deadline):
    if unchanged_run(config, control, control.receipts()):
        return
    with RemoteStore(config) as store:
        receipts = control.receipts()
        interrupted = recover_quarantines(config, control, store, receipts, deadline)
        receipts = control.receipts()
        candidates = active_receipts(receipts)
        candidates = [r for r in candidates if r["status"] in ("registered", "archived")]
        # A missing sealed source without a completed local pruning receipt is unsafe.
        for receipt in candidates:
            assert_source(config, receipt)
        for receipt in sorted(candidates, key=lambda r: (r["registered_ns"], r["id"])):
            archive_one(config, control, store, receipt, deadline)
        # Recheck the WHOLE batch before the first rename/removal, not one by one.
        for receipt in candidates:
            assert_source(config, receipt)
        candidates.sort(key=lambda r: (max((e["mtime_ns"] for e in r["inventory"] if e["type"] == "file"), default=r["root"]["mtime_ns"]), r["root"]["mtime_ns"], r["id"]), reverse=True)
        keepers = candidates[:config["keep_latest"]]
        event("keepers", ids=[r["id"] for r in keepers], healthy=True)
        # An unsealed update set or incomplete migration is not a basis for deleting
        # older recovery points. It must first be explicitly sealed/completed.
        remaining_migrations, remaining_updates = scan_unregistered(config, control.receipts())
        if remaining_migrations or remaining_updates:
            event("pruning-blocked", reason="unregistered-sources", migrations=len(remaining_migrations), updates=len(remaining_updates))
            return
        if not config["recovery_confirmed"]:
            event("pruning-blocked", reason="recovery-not-confirmed")
            return
        if candidates and not keepers:
            fail("no_keeper", "No verified healthy local keeper is available")
        if interrupted and not keepers:
            fail("no_keeper", "Interrupted pruning cannot finish without a verified healthy local keeper")
        if candidates or interrupted:
            publish_recovery_kit(config, control, store, deadline)
        for receipt in interrupted:
            store.assert_pinned()
            for keeper in keepers:
                assert_source(config, keeper)
            finish_prune(control, receipt)
        for receipt in candidates[config["keep_latest"]:]:
            store.assert_pinned()
            # The newest healthy keeper must still be present for every removal.
            for keeper in keepers:
                assert_source(config, keeper)
            begin_prune(config, control, receipt)
        event("run-complete", archived=len(candidates), kept=len(keepers), pruned=max(0, len(candidates) - len(keepers)))


def apply_restore_metadata(destination, manifest):
    root = open_dir(destination)
    try:
        for entry in sorted(manifest["inventory"], key=lambda e: (e["path"].count("/"), e["path"]), reverse=True):
            parent, name = extraction_parent(root, entry["path"])
            try:
                fd = os.open(name, (DIRECTORY if entry["type"] == "directory" else os.O_RDONLY | NOFOLLOW), dir_fd=parent)
                try:
                    os.fchmod(fd, entry["mode"] & 0o777)
                    os.utime(fd, ns=(entry["mtime_ns"], entry["mtime_ns"]))
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                os.close(parent)
        os.fsync(root)
    finally:
        os.close(root)


def restore(config, control, store, archive_id, destination, deadline):
    if not ID.fullmatch(archive_id):
        fail("invalid_id", "Archive IDs must be opaque lowercase UUID hex")
    receipt = control.read(archive_id + ".json", receipt=True)
    validate_receipt(config, receipt)
    if receipt["status"] not in ("archived", "quarantining", "quarantined", "pruned"):
        fail("not_archived", "This snapshot has no verified archive receipt")
    absolute_path(destination)
    for key in ("mount_point", "state_dir", "update_root", "control_dir", "gpg_home"):
        if underneath(destination, config[key]) or underneath(config[key], destination):
            fail("unsafe_restore", "Restore destination must be separate from source, key, and archive roots")
    parent, name = open_parent(destination)
    temporary = None
    try:
        local_filesystem(os.path.dirname(destination))
        if stat_optional(parent, name) is not None:
            fail("destination_exists", "Restore never overwrites an existing destination")
        local_space(parent, receipt)
        temporary = ".omputer-restore-" + uuid.uuid4().hex
        os.mkdir(temporary, 0o700, dir_fd=parent)
        stage = os.path.join(os.path.dirname(destination), temporary)
        manifest = decrypt_verify(config, store, receipt, receipt["archive"]["name"], receipt["archive"], stage, deadline)
        apply_restore_metadata(stage, manifest)
        store.assert_pinned()
        rename_noreplace(parent, temporary, parent, name)
        temporary = None
        os.fsync(parent)
        event("restored", id=archive_id, files=sum(e["type"] == "file" for e in manifest["inventory"]), bytes=source_bytes(receipt))
    finally:
        if temporary is not None:
            # Staging is ours, private, and never contains tar-created links.
            shutil.rmtree(os.path.join(os.path.dirname(destination), temporary))
        os.close(parent)


def status(config, control):
    receipts = control.receipts()
    current = active_receipts(receipts)
    migrations, updates = scan_unregistered(config, receipts)
    queue = [r for r in current if r["status"] == "registered"]
    try:
        last_error = control.read("last-error.json")
    except FileNotFoundError:
        last_error = None
    event("status", version=1, recovery_confirmed=config["recovery_confirmed"],
          queue={"sets": len(queue), "bytes": sum(source_bytes(r) for r in queue)},
          pending_unregistered={"migration": len(migrations), "update": len(updates)},
          counts={state: sum(r["status"] == state for r in receipts) for state in ("registered", "archived", "quarantining", "quarantined", "pruned", "superseded")},
          local_sets=[{"id": r["id"], "kind": r["kind"], "status": r["status"], "bytes": source_bytes(r)} for r in current],
          last_error=last_error)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=os.path.expanduser("~/.config/omputer-nas-backup/config.json"))
    subcommands = parser.add_subparsers(dest="command", required=True)
    registration = subcommands.add_parser("register", help="Seal a completed immutable local snapshot")
    registration.add_argument("path")
    registration.add_argument("--kind", required=True, choices=("migration", "update"))
    subcommands.add_parser("run", help="Archive, authenticate, restore-check, and safely prune older sealed sets")
    subcommands.add_parser("status", help="Print a local queue and recovery summary without contacting the NAS")
    restoration = subcommands.add_parser("restore", help="Restore a trusted archive ID into a new local directory")
    restoration.add_argument("id")
    restoration.add_argument("--destination", required=True)
    arguments = parser.parse_args(argv)
    control = None
    try:
        os.umask(0o077)
        config = load_config(arguments.config)
        with operation_timeout(config["io_timeout_seconds"]) as deadline:
            with Control(config) as control:
                if arguments.command == "register":
                    register(config, control, arguments.path, arguments.kind)
                elif arguments.command == "run":
                    run(config, control, deadline)
                elif arguments.command == "status":
                    status(config, control)
                else:
                    validate_gpg_home(config)
                    with RemoteStore(config) as store:
                        restore(config, control, store, arguments.id, arguments.destination, deadline)
                if arguments.command != "status":
                    control.clear_error()
        return 0
    except (BackupError, OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError, EOFError, KeyboardInterrupt) as error:
        if isinstance(error, BackupError):
            code, message = error.code, error.message
        elif isinstance(error, KeyboardInterrupt):
            code, message = "interrupted", "The operation was interrupted; no unverified source is eligible for pruning"
        else:
            code, message = "operation_failed", "A filesystem, metadata, or subprocess operation failed; no unverified source was eligible for removal"
        diagnostic = {"exception": type(error).__name__}
        if isinstance(error, OSError):
            diagnostic["errno"] = errno.errorcode.get(error.errno, error.errno)
        diagnostic["frames"] = [
            {"function": frame.name, "line": frame.lineno}
            for frame in traceback.extract_tb(error.__traceback__)
            if os.path.basename(frame.filename) == os.path.basename(__file__)
        ]
        # Context managers have closed the lock here. Reacquire it before persisting
        # safe error metadata; never expose exception text or subprocess diagnostics.
        if control is not None and arguments.command != "status":
            with contextlib.suppress(Exception):
                with Control(config) as error_control:
                    error_control.atomic("last-error.json", {"code": code, "message": message, "time_ns": time.time_ns(), **diagnostic})
        event("error", code=code, message=message, **diagnostic)
        return 1


if __name__ == "__main__":
    sys.exit(main())
