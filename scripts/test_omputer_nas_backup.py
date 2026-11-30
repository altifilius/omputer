#!/usr/bin/env python3
"""Isolated data-loss regressions for omputer_nas_backup.

Run with ``python3 -m unittest discover -s scripts -p test_omputer_nas_backup.py``.
Only mount evidence is replaced in ordinary integration tests: GPG, zstd,
archive readback, SQLite checks, receipts, and pruning perform real local I/O.
Explicit fault-injection contexts below affect only this suite's private files.
No test uses the user's NAS, daemon, GPG home, or backup directories.
"""

import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
import uuid


MODULE_PATH = Path(__file__).with_name("omputer_nas_backup.py")
SPEC = importlib.util.spec_from_file_location("omputer_nas_backup_regression", MODULE_PATH)
backup = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = backup
SPEC.loader.exec_module(backup)


class NasBackupSafetyTests(unittest.TestCase):
    """Exercise public commands with private storage and a private encryption key."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for executable in ("gpg", "zstd"):
            if shutil.which(executable) is None:
                raise unittest.SkipTest(f"real encrypted regression tests require {executable}")
        cls.key_temp = tempfile.TemporaryDirectory(prefix="omputer-nas-test-key-")
        cls.addClassCleanup(cls.key_temp.cleanup)
        cls.gpg_home = Path(cls.key_temp.name) / "gnupg"
        cls.gpg_home.mkdir(mode=0o700)
        if shutil.which("gpgconf"):
            cls.addClassCleanup(
                subprocess.run,
                ["gpgconf", "--homedir", str(cls.gpg_home), "--kill", "gpg-agent"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
        subprocess.run(
            [
                "gpg", "--homedir", str(cls.gpg_home), "--batch",
                "--pinentry-mode", "loopback", "--passphrase", "",
                "--quick-generate-key", "Omputer isolated regression <test@invalid>",
                "future-default", "default", "0",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=90,
            check=True,
        )
        listing = subprocess.run(
            ["gpg", "--homedir", str(cls.gpg_home), "--batch", "--with-colons", "--list-keys"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=True,
        )
        cls.recipient = next(
            line.split(":")[9]
            for line in listing.stdout.decode("utf-8").splitlines()
            if line.startswith("fpr:")
        )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="omputer-nas-regression-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.mount = self.root / "pretend-nas"
        self.state = self.root / "state"
        self.updates = self.root / "updates"
        self.control = self.root / "control"
        for directory in (self.mount, self.state, self.updates, self.control):
            directory.mkdir(mode=0o700)
        self.remote = self.mount / "private" / "archives"
        self.remote.mkdir(parents=True, mode=0o700)
        self.store_id = str(uuid.uuid4())
        self.marker = self.remote / ".omputer-archive-store"
        self.marker.write_text(self.store_id + "\n", encoding="utf-8")
        self.config = {
            "version": 1,
            "mount_point": str(self.mount),
            "mount_source": "//192.0.2.1/isolated-test-only",
            "remote_relative": "private/archives",
            "store_id": self.store_id,
            "state_dir": str(self.state),
            "update_root": str(self.updates),
            "control_dir": str(self.control),
            "gpg_home": str(self.gpg_home),
            "recipient": self.recipient,
            "recovery_confirmed": True,
            "keep_latest": 1,
            "io_timeout_seconds": 30,
        }
        self.config_path = self.root / "config.json"
        self.write_config()
        self.order = 0

    def write_config(self):
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        self.config_path.chmod(0o600)

    def mount_evidence(self, config):
        self.assertEqual(config["mount_point"], str(self.mount))
        self.assertTrue(self.mount.is_relative_to(self.root))
        return {
            "mount_id": "isolated-regression-fixture",
            "mount_source": config["mount_source"],
            "fstype": "cifs",
            "device": self.mount.stat().st_dev,
        }

    def cli(self, *arguments, mounted=True, success=True):
        stdout = io.StringIO()
        stderr = io.StringIO()
        mount_context = (
            mock.patch.object(backup, "mount_evidence", side_effect=self.mount_evidence)
            if mounted else contextlib.nullcontext()
        )
        previous_umask = os.umask(0o077)
        try:
            with mount_context, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    code = backup.main(["--config", str(self.config_path), *map(str, arguments)])
                except SystemExit as error:
                    code = error.code
        finally:
            os.umask(previous_umask)
        output = stdout.getvalue()
        # The public CLI must emit actual structured events, even for failures.
        events = [json.loads(line) for line in output.splitlines() if line.strip()]
        self.assertTrue(events, "CLI returned without a structured result event")
        self.assertTrue(all(isinstance(event, dict) for event in events), output)
        self.assertIsInstance(code, int, stderr.getvalue())
        if success:
            self.assertEqual(code, 0, output + stderr.getvalue())
        else:
            self.assertNotEqual(code, 0, output + stderr.getvalue())
        return events

    def stamp_tree(self, root):
        """Use explicit mtimes; tests do not rely on sleeps or filesystem tick size."""
        self.order += 1
        stamp = 1_700_000_000_000_000_000 + self.order * 10_000_000_000
        paths = [root, *root.rglob("*")] if root.is_dir() else [root]
        for path in reversed(paths):
            os.utime(path, ns=(stamp, stamp), follow_symlinks=False)
        return stamp

    def make_update(self, name, value=None):
        directory = self.updates / name
        directory.mkdir(mode=0o700)
        self.make_database(directory / "omputer.sqlite", value or name)
        metadata = directory / "metadata"
        metadata.mkdir()
        (metadata / "producer.json").write_text(
            json.dumps({"name": name, "sealed": True}), encoding="utf-8"
        )
        self.stamp_tree(directory)
        return directory

    @staticmethod
    def make_database(path, value):
        with contextlib.closing(sqlite3.connect(path)) as database:
            database.execute("CREATE TABLE facts (value TEXT NOT NULL)")
            database.execute("INSERT INTO facts VALUES (?)", (value,))
            database.commit()

    def register(self, source, kind="update"):
        self.cli("register", source, "--kind", kind)
        matches = [entry for entry in self.receipts() if entry["source"] == str(source)]
        self.assertEqual(len(matches), 1)
        return matches[0]["id"]

    def receipts(self):
        return [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted((self.control / "receipts").glob("*.json"))
        ]

    def receipt(self, archive_id):
        return json.loads(
            (self.control / "receipts" / f"{archive_id}.json").read_text(encoding="utf-8")
        )

    def archive(self, archive_id):
        path = self.remote / f"{archive_id}.tar.zst.gpg"
        self.assertTrue(path.is_file(), f"no published encrypted archive for {archive_id}")
        return path

    @staticmethod
    def tree_hashes(root):
        return {
            path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*")
            if path.is_file()
        }

    def decode_archive(self, archive_id):
        decrypted = subprocess.run(
            ["gpg", "--homedir", str(self.gpg_home), "--batch", "--decrypt", str(self.archive(archive_id))],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            check=True,
        )
        return subprocess.run(
            ["zstd", "--decompress", "--stdout", "--quiet"],
            input=decrypted.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            check=True,
        ).stdout

    def test_missing_real_mount_never_writes_into_local_fallback(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        self.register(older)
        self.register(newer)
        before = self.tree_hashes(self.mount)
        self.cli("run", mounted=False, success=False)
        self.assertEqual(self.tree_hashes(self.mount), before)
        self.assertTrue(older.is_dir())
        self.assertTrue(newer.is_dir())
        self.assertFalse(list(self.remote.glob("*.gpg*")))

    def test_wrong_store_marker_refuses_archive_and_prune(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        self.register(older)
        self.register(newer)
        self.marker.write_text(str(uuid.uuid4()) + "\n", encoding="utf-8")
        before = self.tree_hashes(self.mount)
        self.cli("run", success=False)
        self.assertEqual(self.tree_hashes(self.mount), before)
        self.assertTrue(older.exists())
        self.assertTrue(newer.exists())

    def test_real_encrypted_roundtrip_restores_sqlite_and_nested_files(self):
        source = self.make_update("roundtrip", "private regression row")
        original = self.tree_hashes(source)
        archive_id = self.register(source)
        self.cli("run")
        receipt = self.receipt(archive_id)
        self.assertEqual(receipt["status"], "archived")
        encrypted = self.archive(archive_id).read_bytes()
        self.assertNotIn(b"SQLite format 3", encrypted)
        self.assertNotIn(b"private regression row", encrypted)
        self.assertNotIn(b"producer.json", encrypted)
        self.assertEqual(hashlib.sha256(encrypted).hexdigest(), receipt["archive"]["cipher_sha256"])
        self.assertEqual(len(encrypted), receipt["archive"]["cipher_size"])
        destination = self.root / "restored"
        self.cli("restore", archive_id, "--destination", destination)
        self.assertEqual(self.tree_hashes(destination), original)
        with contextlib.closing(sqlite3.connect(f"file:{destination / 'omputer.sqlite'}?mode=ro", uri=True)) as database:
            self.assertEqual(database.execute("PRAGMA quick_check").fetchone(), ("ok",))
            self.assertEqual(database.execute("SELECT value FROM facts").fetchone(), ("private regression row",))
        self.assertEqual(self.tree_hashes(source), original)
        remote_names = {path.name for path in self.remote.iterdir()}
        self.assertIn(".omputer-archive-store", remote_names)
        self.assertIn(f"{archive_id}.tar.zst.gpg", remote_names)
        for name in remote_names - {".omputer-archive-store", f"{archive_id}.tar.zst.gpg"}:
            self.assertRegex(name, r"^recovery-[0-9a-f]{32}\.tar\.zst\.gpg$")
        self.assertEqual((self.control.stat().st_mode & 0o777), 0o700)
        self.assertEqual(((self.control / "receipts" / f"{archive_id}.json").stat().st_mode & 0o777), 0o600)

    def test_signed_recovery_kit_restores_pruned_set_after_local_catalog_loss(self):
        older = self.make_update("older-disaster-recovery", "recover this old pruned row")
        newer = self.make_update("newer-local-keeper")
        original_hashes = self.tree_hashes(older)
        older_id = self.register(older)
        newer_id = self.register(newer)
        self.cli("run")
        self.assertFalse(older.exists())
        self.assertTrue(newer.is_dir())
        kits = sorted(self.remote.glob("recovery-*.tar.zst.gpg"))
        self.assertEqual(len(kits), 1, "first pruning batch must publish its recovery catalog")
        decrypted = subprocess.run(
            ["gpg", "--homedir", str(self.gpg_home), "--batch", "--status-fd", "2", "--decrypt", str(kits[0])],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            check=True,
        )
        signatures = [
            line.split()
            for line in decrypted.stderr.decode("utf-8", errors="replace").splitlines()
            if line.startswith("[GNUPG:] VALIDSIG ")
        ]
        self.assertTrue(signatures, "recovery catalog was not signed and verified")
        self.assertTrue(any(fields[-1] == self.recipient for fields in signatures))
        tar_bytes = subprocess.run(
            ["zstd", "--decompress", "--stdout", "--quiet"],
            input=decrypted.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            check=True,
        ).stdout
        recovered = self.root / "recovered-kit"
        recovered.mkdir(mode=0o700)
        with contextlib.redirect_stdout(io.StringIO()):
            backup.safe_extract(io.BytesIO(tar_bytes), str(recovered))
        old_catalog = json.loads((recovered / "receipts" / f"{older_id}.json").read_text(encoding="utf-8"))
        self.assertEqual(old_catalog["status"], "archived")
        self.assertEqual(old_catalog["archive"]["name"], f"{older_id}.tar.zst.gpg")
        self.assertTrue((recovered / "receipts" / f"{newer_id}.json").is_file())
        self.assertTrue((recovered / "RECOVERY.txt").is_file())
        recovered_config = json.loads((recovered / "config.json").read_text(encoding="utf-8"))
        self.assertFalse(recovered_config["recovery_confirmed"])
        self.assertEqual(recovered_config["recipient"], self.recipient)
        # Remove the actual local trusted catalog/config, not just an in-memory
        # reference. Only NAS ciphertext and the isolated recovery key survive.
        shutil.rmtree(self.control)
        self.config_path.unlink()
        self.control = self.root / "fresh-recovery-control"
        self.control.mkdir(mode=0o700)
        (self.control / "work").mkdir(mode=0o700)
        receipts = self.control / "receipts"
        receipts.mkdir(mode=0o700)
        for path in (recovered / "receipts").glob("*.json"):
            destination = receipts / path.name
            shutil.copyfile(path, destination)
            destination.chmod(0o600)
        recovered_config["control_dir"] = str(self.control)
        recovered_config["gpg_home"] = str(self.gpg_home)
        self.config = recovered_config
        self.config_path = self.root / "fresh-recovery-config.json"
        self.write_config()
        helper = recovered / "omputer_nas_backup.py"
        spec = importlib.util.spec_from_file_location("omputer_nas_recovered_fixture", helper)
        recovered_module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {spec.name: recovered_module}):
            spec.loader.exec_module(recovered_module)
            with mock.patch.object(sys.modules[__name__], "backup", recovered_module):
                destination = self.root / "disaster-restored-old-set"
                self.cli("restore", older_id, "--destination", destination)
        self.assertEqual(self.tree_hashes(destination), original_hashes)
        with contextlib.closing(sqlite3.connect(destination / "omputer.sqlite")) as database:
            self.assertEqual(database.execute("PRAGMA quick_check").fetchone(), ("ok",))
            self.assertEqual(database.execute("SELECT value FROM facts").fetchone(), ("recover this old pruned row",))

    def test_mutation_after_registration_aborts_whole_prune_batch(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        older_id = self.register(older)
        self.register(newer)
        changed = older / "metadata" / "producer.json"
        changed.write_text('{"producer_changed_after_seal": true}', encoding="utf-8")
        changed_bytes = changed.read_bytes()
        self.cli("run", success=False)
        self.assertEqual(changed.read_bytes(), changed_bytes)
        self.assertTrue(newer.exists())
        self.assertNotEqual(self.receipt(older_id)["status"], "pruned")

    def test_mutation_after_real_verification_still_prevents_any_deletion(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        older_id = self.register(older)
        newer_id = self.register(newer)
        actual_extract = backup.safe_extract
        changed = older / "metadata" / "producer.json"
        injected = []

        def mutate_after_verification(*args, **kwargs):
            result = actual_extract(*args, **kwargs)
            if not injected:
                changed.write_text("producer changed during readback verification", encoding="utf-8")
                injected.append(True)
            return result

        with mock.patch.object(backup, "safe_extract", side_effect=mutate_after_verification):
            self.cli("run", success=False)
        self.assertEqual(injected, [True])
        self.assertTrue(older.exists())
        self.assertTrue(newer.exists())
        self.assertEqual(changed.read_text(encoding="utf-8"), "producer changed during readback verification")
        for archive_id in (older_id, newer_id):
            self.assertNotEqual(self.receipt(archive_id)["status"], "pruned")

    def test_closed_update_preserves_wal_and_shm_as_one_set(self):
        writer_root = self.root / "producer-writer"
        writer_root.mkdir(mode=0o700)
        writer_path = writer_root / "omputer.sqlite"
        source = self.updates / "sealed-wal-set"
        source.mkdir(mode=0o700)
        with contextlib.closing(sqlite3.connect(writer_path)) as database:
            self.assertEqual(database.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            database.execute("PRAGMA wal_autocheckpoint=0")
            database.execute("CREATE TABLE facts (value TEXT NOT NULL)")
            database.execute("INSERT INTO facts VALUES ('row present only in WAL')")
            database.commit()
            for suffix in ("", "-wal", "-shm"):
                producer_file = writer_root / ("omputer.sqlite" + suffix)
                self.assertTrue(producer_file.is_file())
                shutil.copyfile(producer_file, source / producer_file.name)
        # The producer is now closed; the registered set contains an untouched
        # snapshot of all three files, not a live SQLite writer.
        self.stamp_tree(source)
        original = self.tree_hashes(source)
        archive_id = self.register(source)
        self.cli("run")
        self.assertEqual(self.tree_hashes(source), original)
        destination = self.root / "wal-restored"
        self.cli("restore", archive_id, "--destination", destination)
        self.assertEqual(self.tree_hashes(destination), original)
        with contextlib.closing(sqlite3.connect(f"file:{destination / 'omputer.sqlite'}?mode=ro", uri=True)) as database:
            self.assertEqual(database.execute("PRAGMA quick_check").fetchone(), ("ok",))
            self.assertEqual(database.execute("SELECT value FROM facts").fetchone(), ("row present only in WAL",))

    def test_auto_migration_requires_matching_completed_version_marker(self):
        version = "99.0.0"
        active = self.state / "omputer.sqlite"
        self.make_database(active, "active daemon must stay untouched")
        (self.state / "omputer.sqlite-wal").write_bytes(b"active WAL sentinel")
        (self.state / "omputer.sqlite-shm").write_bytes(b"active SHM sentinel")
        active_bytes = {
            path.name: path.read_bytes()
            for path in self.state.iterdir()
        }
        snapshot = self.state / f"migration-before-{version}-{uuid.uuid4()}.sqlite"
        self.make_database(snapshot, "completed migration snapshot")
        snapshot_stamp = self.stamp_tree(snapshot)
        marker = self.state / "database-version"
        marker.write_text("98.0.0", encoding="utf-8")
        os.utime(marker, ns=(snapshot_stamp + 1, snapshot_stamp + 1))
        self.cli("run")
        self.assertEqual(self.receipts(), [])
        marker.write_text(version, encoding="utf-8")
        os.utime(marker, ns=(snapshot_stamp - 1, snapshot_stamp - 1))
        self.cli("run")
        self.assertEqual(self.receipts(), [])
        os.utime(marker, ns=(snapshot_stamp + 1, snapshot_stamp + 1))
        self.cli("run")
        matches = [entry for entry in self.receipts() if entry["source"] == str(snapshot)]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["status"], "archived")
        self.assertTrue(snapshot.is_file())
        destination = self.root / "migration-restored"
        self.cli("restore", matches[0]["id"], "--destination", destination)
        with contextlib.closing(sqlite3.connect(destination / snapshot.name)) as database:
            self.assertEqual(database.execute("SELECT value FROM facts").fetchone(), ("completed migration snapshot",))
        for name, data in active_bytes.items():
            self.assertEqual((self.state / name).read_bytes(), data)
        self.cli("register", active, "--kind", "migration", success=False)

    def test_new_migration_marker_does_not_invalidate_previous_sealed_snapshot(self):
        active = self.state / "omputer.sqlite"
        self.make_database(active, "active daemon database")
        (self.state / "omputer.sqlite-wal").write_bytes(b"unchanged active WAL")
        (self.state / "omputer.sqlite-shm").write_bytes(b"unchanged active SHM")
        active_bytes = {path.name: path.read_bytes() for path in self.state.iterdir()}
        marker = self.state / "database-version"
        older = self.state / f"migration-before-99.0.0-{uuid.uuid4()}.sqlite"
        self.make_database(older, "older completed migration")
        older_stamp = self.stamp_tree(older)
        older_hash = hashlib.sha256(older.read_bytes()).hexdigest()
        marker.write_text("99.0.0", encoding="utf-8")
        os.utime(marker, ns=(older_stamp + 1, older_stamp + 1))
        self.cli("run")
        older_receipt = next(entry for entry in self.receipts() if entry["source"] == str(older))
        self.assertEqual(older_receipt["status"], "archived")
        self.assertTrue(older_receipt["auto_registered"])
        self.assertTrue(older.is_file())
        newer = self.state / f"migration-before-99.1.0-{uuid.uuid4()}.sqlite"
        self.make_database(newer, "newer completed migration")
        newer_stamp = self.stamp_tree(newer)
        newer_hash = hashlib.sha256(newer.read_bytes()).hexdigest()
        marker.write_text("99.1.0", encoding="utf-8")
        os.utime(marker, ns=(newer_stamp + 1, newer_stamp + 1))
        self.cli("run")
        self.assertFalse(older.exists())
        self.assertEqual(self.receipt(older_receipt["id"])["status"], "pruned")
        newer_receipt = next(entry for entry in self.receipts() if entry["source"] == str(newer))
        self.assertEqual(newer_receipt["status"], "archived")
        self.assertTrue(newer_receipt["auto_registered"])
        self.assertEqual(hashlib.sha256(newer.read_bytes()).hexdigest(), newer_hash)
        self.assertEqual(marker.read_text(encoding="utf-8"), "99.1.0")
        for name, content in active_bytes.items():
            self.assertEqual((self.state / name).read_bytes(), content)
        destination = self.root / "previous-upgrade-restored"
        self.cli("restore", older_receipt["id"], "--destination", destination)
        self.assertEqual(hashlib.sha256((destination / older.name).read_bytes()).hexdigest(), older_hash)
        self.cli("run")
        self.assertEqual(self.receipt(newer_receipt["id"])["status"], "archived")
        self.assertTrue(newer.is_file())

    def test_symlinked_remote_directory_never_receives_ciphertext(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        self.register(older)
        self.register(newer)
        redirected = self.root / "redirected-archive-root"
        self.remote.rename(redirected)
        self.remote.symlink_to(redirected, target_is_directory=True)
        original = self.tree_hashes(redirected)
        self.cli("run", success=False)
        self.assertEqual(self.tree_hashes(redirected), original)
        self.assertTrue(older.is_dir())
        self.assertTrue(newer.is_dir())

    def test_invalid_newest_sqlite_never_causes_healthy_older_source_deletion(self):
        older = self.make_update("older-healthy")
        newest = self.make_update("newest-corrupt")
        (newest / "omputer.sqlite").write_bytes(b"not a SQLite database")
        self.stamp_tree(newest)
        older_id = self.register(older)
        self.register(newest)
        original = self.tree_hashes(older)
        self.cli("run", success=False)
        self.assertEqual(self.tree_hashes(older), original)
        self.assertTrue(newest.exists())
        self.assertNotEqual(self.receipt(older_id)["status"], "pruned")

    @contextlib.contextmanager
    def faulty_remote_write(self, corrupt=False):
        """Fault only writes into this fixture's remote partial, never other I/O."""
        real_write = os.write
        injected = []

        def write(fd, data):
            try:
                path = Path(os.readlink(f"/proc/self/fd/{fd}"))
            except OSError:
                path = None
            is_fixture_partial = (
                path is not None and path.parent == self.remote and path.name.endswith(".partial")
            )
            if is_fixture_partial and not injected and data:
                injected.append(path)
                if not corrupt:
                    raise OSError(errno.EIO, "injected isolated fixture transfer failure")
                changed = bytearray(data)
                changed[len(changed) // 2] ^= 0x80
                return real_write(fd, changed)
            return real_write(fd, data)

        with mock.patch.object(backup.os, "write", side_effect=write):
            yield injected

    def test_failed_transfer_preserves_all_sources_and_is_retryable(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        older_id = self.register(older)
        newer_id = self.register(newer)
        before = {source.name: self.tree_hashes(source) for source in (older, newer)}
        with self.faulty_remote_write() as injected:
            self.cli("run", success=False)
        self.assertEqual(len(injected), 1, "fault did not reach the real ciphertext pump")
        for source in (older, newer):
            self.assertEqual(self.tree_hashes(source), before[source.name])
        failed_id = injected[0].name.split(".")[1]
        self.assertFalse((self.remote / f"{failed_id}.tar.zst.gpg").exists())
        self.cli("run")
        self.assertFalse(older.exists())
        self.assertTrue(newer.is_dir())
        self.archive(older_id)
        self.archive(newer_id)

    def test_bounded_network_writer_roundtrips_incompressible_payload(self):
        source = self.make_update("bounded-network")
        payload = os.urandom(2 * 1024 * 1024 + 177)
        (source / "binary-payload.bin").write_bytes(payload)
        self.stamp_tree(source)
        archive_id = self.register(source)
        real_write = os.write

        def bounded_write(fd, data):
            try:
                path = Path(os.readlink(f"/proc/self/fd/{fd}"))
            except OSError:
                path = None
            if path is not None and path.parent == self.remote and path.name.endswith(".partial"):
                if len(data) > 65536:
                    raise OSError(errno.EFAULT, "isolated transport buffer bound")
                return real_write(fd, memoryview(data)[:32768])
            return real_write(fd, data)

        with mock.patch.object(backup.os, "write", side_effect=bounded_write):
            self.cli("run")
        destination = self.root / "bounded-network-restored"
        self.cli("restore", archive_id, "--destination", destination)
        self.assertEqual((destination / "binary-payload.bin").read_bytes(), payload)
        self.assertTrue(source.is_dir())

    def test_corrupted_transfer_is_not_published_and_preserves_sources(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        older_id = self.register(older)
        self.register(newer)
        before = {source.name: self.tree_hashes(source) for source in (older, newer)}
        with self.faulty_remote_write(corrupt=True) as injected:
            self.cli("run", success=False)
        self.assertEqual(len(injected), 1, "fault did not corrupt real remote bytes")
        for source in (older, newer):
            self.assertEqual(self.tree_hashes(source), before[source.name])
        failed_id = injected[0].name.split(".")[1]
        self.assertFalse((self.remote / f"{failed_id}.tar.zst.gpg").exists())
        self.assertNotEqual(self.receipt(older_id)["status"], "pruned")

    def test_keep_latest_and_already_pruned_rerun_are_idempotent(self):
        sources = [self.make_update(name) for name in ("oldest", "middle", "latest")]
        # Deliberately register newest first: producer completion mtime, not
        # registration order or path spelling, must select the local keeper.
        ids_by_source = {source: self.register(source) for source in reversed(sources)}
        ids = [ids_by_source[source] for source in sources]
        self.cli("run")
        self.assertFalse(sources[0].exists())
        self.assertFalse(sources[1].exists())
        self.assertTrue(sources[2].is_dir())
        self.assertEqual([self.receipt(archive_id)["status"] for archive_id in ids], ["pruned", "pruned", "archived"])
        before = self.tree_hashes(self.remote)
        self.cli("run")
        self.cli("status")
        self.assertEqual(self.tree_hashes(self.remote), before)
        self.cli("run")
        self.assertEqual(self.tree_hashes(self.remote), before)
        self.assertTrue(sources[2].is_dir())
        # Re-registering an unchanged keeper must not create another receipt.
        self.assertEqual(self.register(sources[2]), ids[2])
        self.assertEqual(len(self.receipts()), 3)
        # A later completed set must become the keeper, not an already-pruned receipt.
        newest = self.make_update("newest")
        newest_id = self.register(newest)
        self.cli("run")
        self.assertFalse(sources[2].exists())
        self.assertTrue(newest.is_dir())
        self.assertEqual(self.receipt(newest_id)["status"], "archived")
        destination = self.root / "restored-pruned-oldest"
        self.cli("restore", ids[0], "--destination", destination)
        with contextlib.closing(sqlite3.connect(destination / "omputer.sqlite")) as database:
            self.assertEqual(database.execute("SELECT value FROM facts").fetchone(), ("oldest",))

    def test_registered_source_replaced_by_symlink_never_deletes_either_tree(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        older_id = self.register(older)
        self.register(newer)
        moved_original = self.root / "producer-moved-original"
        older.rename(moved_original)
        older.symlink_to(newer, target_is_directory=True)
        original = self.tree_hashes(moved_original)
        latest = self.tree_hashes(newer)
        self.cli("run", success=False)
        self.assertTrue(older.is_symlink())
        self.assertEqual(self.tree_hashes(moved_original), original)
        self.assertEqual(self.tree_hashes(newer), latest)
        self.assertNotEqual(self.receipt(older_id)["status"], "pruned")

    def test_file_mtime_dominates_root_mtime_when_selecting_keeper(self):
        older = self.make_update("a-older")
        newer = self.make_update("z-newer")
        newest_file_time = (newer / "omputer.sqlite").stat().st_mtime_ns
        os.utime(older, ns=(newest_file_time + 1_000_000, newest_file_time + 1_000_000))
        self.register(newer)
        self.register(older)
        self.cli("run")
        self.assertFalse(older.exists())
        self.assertTrue(newer.is_dir())

    def test_previously_archived_corruption_blocks_later_pruning(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        older_id = self.register(older)
        self.register(newer)
        self.config["recovery_confirmed"] = False
        self.write_config()
        self.cli("run")
        original = {source.name: self.tree_hashes(source) for source in (older, newer)}
        archive = self.archive(older_id)
        ciphertext = bytearray(archive.read_bytes())
        ciphertext[len(ciphertext) // 2] ^= 0x40
        archive.write_bytes(ciphertext)
        self.config["recovery_confirmed"] = True
        self.write_config()
        self.cli("run", success=False)
        for source in (older, newer):
            self.assertTrue(source.is_dir())
            self.assertEqual(self.tree_hashes(source), original[source.name])
        self.assertNotEqual(self.receipt(older_id)["status"], "pruned")

    def test_recovery_confirmation_is_required_before_pruning(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        ids = [self.register(source) for source in (older, newer)]
        self.config["recovery_confirmed"] = False
        self.write_config()
        self.cli("run")
        self.assertTrue(older.exists())
        self.assertTrue(newer.exists())
        for archive_id in ids:
            self.archive(archive_id)
            self.assertEqual(self.receipt(archive_id)["status"], "archived")
        self.config["recovery_confirmed"] = True
        self.write_config()
        self.cli("run")
        self.assertFalse(older.exists())
        self.assertTrue(newer.exists())

    def test_interrupted_quarantine_deletion_recovers_from_trusted_receipt(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        older_id = self.register(older)
        newer_id = self.register(newer)
        keeper_hashes = self.tree_hashes(newer)
        real_unlink = os.unlink
        removed = []
        interrupted = []
        quarantine_name = ".omputer-nas-prune-" + older_id

        def unlink(path, *, dir_fd=None):
            parent = Path(os.readlink(f"/proc/self/fd/{dir_fd}")) if dir_fd is not None else None
            in_fixture_quarantine = (
                parent is not None
                and parent.is_relative_to(self.updates)
                and quarantine_name in parent.parts
            )
            if in_fixture_quarantine:
                if removed and not interrupted:
                    interrupted.append(True)
                    raise OSError(errno.EIO, "injected isolated mid-prune interruption")
                removed.append(str(parent / path))
            return real_unlink(path, dir_fd=dir_fd)

        with mock.patch.object(backup.os, "unlink", side_effect=unlink):
            self.cli("run", success=False)
        self.assertEqual(len(removed), 1, "did not remove one real quarantined fixture file")
        self.assertEqual(interrupted, [True])
        receipt = self.receipt(older_id)
        self.assertEqual(receipt["status"], "quarantined")
        quarantine = Path(receipt["quarantine"]["path"])
        self.assertTrue(quarantine.is_relative_to(self.updates))
        self.assertTrue(quarantine.is_dir())
        self.assertFalse(older.exists())
        self.assertEqual(self.tree_hashes(newer), keeper_hashes)
        self.archive(older_id)
        self.archive(newer_id)
        self.cli("run")
        self.assertEqual(self.receipt(older_id)["status"], "pruned")
        self.assertFalse(quarantine.exists())
        self.assertEqual(self.tree_hashes(newer), keeper_hashes)
        self.cli("run")
        self.assertEqual(self.receipt(newer_id)["status"], "archived")
        destination = self.root / "interrupted-prune-restored"
        self.cli("restore", older_id, "--destination", destination)
        with contextlib.closing(sqlite3.connect(destination / "omputer.sqlite")) as database:
            self.assertEqual(database.execute("SELECT value FROM facts").fetchone(), ("older",))

    def test_status_reports_real_queue_bytes_and_unregistered_sets(self):
        source = self.make_update("sealed")
        pending = self.make_update("not-yet-sealed")
        expected_bytes = sum(path.stat().st_size for path in source.rglob("*") if path.is_file())
        self.register(source)
        events = self.cli("status", mounted=False)
        status = next(event for event in events if event["event"] == "status")
        self.assertEqual(status["queue"], {"sets": 1, "bytes": expected_bytes})
        self.assertEqual(status["pending_unregistered"], {"migration": 0, "update": 1})
        self.assertEqual(status["counts"]["registered"], 1)
        self.assertIsNone(status["last_error"])
        self.cli("run")
        self.assertTrue(source.is_dir())
        self.assertTrue(pending.is_dir())
        status = next(event for event in self.cli("status", mounted=False) if event["event"] == "status")
        self.assertEqual(status["queue"], {"sets": 0, "bytes": 0})
        self.assertEqual(status["pending_unregistered"]["update"], 1)

    def test_unregistered_update_directory_is_never_inferred_complete(self):
        source = self.make_update("not-sealed-by-producer")
        before = self.tree_hashes(source)
        self.cli("run")
        self.assertEqual(self.tree_hashes(source), before)
        self.assertEqual(self.receipts(), [])
        self.assertFalse(list(self.remote.glob("*.gpg")))

    def test_register_rejects_linked_sources_and_special_entries(self):
        source = self.make_update("real")
        link = self.updates / "linked"
        link.symlink_to(source, target_is_directory=True)
        self.cli("register", link, "--kind", "update", success=False)
        outside = self.root / "outside-secret"
        outside.write_text("must stay outside archives", encoding="utf-8")
        (source / "linked-secret").symlink_to(outside)
        self.cli("register", source, "--kind", "update", success=False)
        (source / "linked-secret").unlink()
        os.mkfifo(source / "producer-pipe", 0o600)
        self.cli("register", source, "--kind", "update", success=False)
        self.assertEqual(self.receipts(), [])
        self.assertEqual(outside.read_text(encoding="utf-8"), "must stay outside archives")

    def test_restore_refuses_ciphertext_corruption_and_existing_destination(self):
        source = self.make_update("source")
        archive_id = self.register(source)
        self.cli("run")
        destination = self.root / "existing"
        destination.mkdir()
        sentinel = destination / "do-not-overwrite"
        sentinel.write_text("preserved", encoding="utf-8")
        self.cli("restore", archive_id, "--destination", destination, success=False)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserved")
        archive = self.archive(archive_id)
        encrypted = bytearray(archive.read_bytes())
        encrypted[len(encrypted) // 2] ^= 0x40
        archive.write_bytes(encrypted)
        destination = self.root / "corrupt-restore"
        self.cli("restore", archive_id, "--destination", destination, success=False)
        self.assertFalse(destination.exists())
        self.assertTrue(source.is_dir())

    def test_safe_extract_rejects_traversal_symlink_and_hardlink_members(self):
        source = self.make_update("source")
        archive_id = self.register(source)
        self.cli("run")
        original = self.decode_archive(archive_id)
        valid_destination = self.root / "valid-extraction-control"
        valid_destination.mkdir(mode=0o700)
        with contextlib.redirect_stdout(io.StringIO()):
            backup.safe_extract(io.BytesIO(original), str(valid_destination))
        self.assertEqual(self.tree_hashes(valid_destination), self.tree_hashes(source))
        outside = self.root / "escape.sqlite"
        for attack in ("traversal", "absolute", "symlink", "hardlink"):
            with self.subTest(attack=attack):
                forged = io.BytesIO()
                with tarfile.open(fileobj=io.BytesIO(original), mode="r:") as valid:
                    with tarfile.open(fileobj=forged, mode="w") as invalid:
                        replaced = False
                        for member in valid:
                            data = valid.extractfile(member) if member.isfile() else None
                            if member.name.startswith("payload/") and member.isfile() and not replaced:
                                replaced = True
                                if attack == "traversal":
                                    member.name = "payload/../../escape.sqlite"
                                elif attack == "absolute":
                                    member.name = str(outside)
                                else:
                                    member.type = tarfile.SYMTYPE if attack == "symlink" else tarfile.LNKTYPE
                                    member.linkname = str(outside)
                                    member.size = 0
                                    data = None
                            invalid.addfile(member, data)
                self.assertTrue(replaced, "real encrypted archive lacked a payload to forge")
                destination = self.root / f"extract-{attack}"
                destination.mkdir(mode=0o700)
                forged.seek(0)
                with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(backup.BackupError):
                    backup.safe_extract(forged, str(destination))
                self.assertFalse(outside.exists())
                self.assertFalse(any(path.is_symlink() for path in destination.rglob("*")))
                self.assertTrue(source.is_dir())



    def enable_vault(self):
        vault = self.root / "vault"
        report_root = vault / "omputer" / "Raporlar"
        report_root.mkdir(parents=True, mode=0o700)
        (vault / "Notlar").mkdir(mode=0o700)
        documents = {
            "README.md": "# Vault\n\nHuman root note.\n",
            "Belge-Indeksi.md": "# Belge indeksi\n\nHistorical human analysis.\n",
            "Proje-Haritasi.md": "# Harita\n\nHuman project map.\n",
            "Notlar/Proje-Durumlari.md": "# Durumlar\n\nHuman status note.\n",
            "omputer/Raporlar/README.md": "# Raporlar\n\nHuman report index.\n",
            "omputer/Raporlar/2026-11-01-verified-work.md": "# Existing report\n\nRetained report text.\n",
        }
        for relative, text in documents.items():
            path = vault / relative
            path.write_text(text, encoding="utf-8")
            path.chmod(0o600)
        self.config.update(vault_root=str(vault), vault_report_roots=["omputer/Raporlar"])
        self.write_config()
        return vault, report_root

    def test_missing_vault_document_blocks_every_nas_write_and_source_removal(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        self.register(older)
        self.register(newer)
        vault, _ = self.enable_vault()
        (vault / "Belge-Indeksi.md").unlink()
        before = self.tree_hashes(self.remote)
        with mock.patch.object(backup, "RemoteStore", side_effect=AssertionError("NAS must not open")):
            events = self.cli("run", success=False)
        self.assertEqual(events[-1]["code"], "vault_prepare_failed")
        self.assertEqual(self.tree_hashes(self.remote), before)
        self.assertTrue(older.is_dir())
        self.assertTrue(newer.is_dir())

    def test_report_and_indexes_exist_before_first_ciphertext_then_real_restore(self):
        older = self.make_update("older")
        newer = self.make_update("newer")
        older_id = self.register(older)
        self.register(newer)
        vault, report_root = self.enable_vault()
        original_encrypt = backup.encrypt_to_remote
        observed = []

        def encrypt(config, store, receipt, partial, deadline, signed=False):
            reports = list(report_root.glob("*-gunluk-arsiv-hazirligi.md"))
            self.assertEqual(len(reports), 1)
            relative = reports[0].relative_to(vault).as_posix()
            self.assertIn(relative, (vault / "README.md").read_text())
            self.assertIn(relative, (vault / "Belge-Indeksi.md").read_text())
            self.assertTrue(older.exists())
            self.assertTrue(newer.exists())
            observed.append(receipt["id"])
            return original_encrypt(config, store, receipt, partial, deadline, signed=signed)

        with mock.patch.object(backup, "encrypt_to_remote", side_effect=encrypt):
            self.cli("run")
        self.assertIn(older_id, observed)
        self.assertFalse(older.exists())
        self.assertTrue(newer.is_dir())
        destination = self.root / "vault-first-restored"
        self.cli("restore", older_id, "--destination", destination)
        self.assertEqual((destination / "metadata" / "producer.json").read_bytes(),
                         json.dumps({"name": "older", "sealed": True}).encode())
        self.assertIn("Human root note.", (vault / "README.md").read_text())

    def test_nas_failure_keeps_prepared_report_and_records_actual_failure(self):
        source = self.make_update("pending")
        archive_id = self.register(source)
        vault, report_root = self.enable_vault()
        self.cli("run", mounted=False, success=False)
        reports = list(report_root.glob("*-gunluk-arsiv-hazirligi.md"))
        self.assertEqual(len(reports), 1)
        self.assertIn(archive_id, reports[0].read_text())
        self.assertIn(reports[0].relative_to(vault).as_posix(), (vault / "README.md").read_text())
        self.assertTrue(source.is_dir())
        self.assertEqual(self.receipt(archive_id)["status"], "registered")
        self.assertFalse(list(self.remote.glob("*.gpg")))


if __name__ == "__main__":
    unittest.main()
