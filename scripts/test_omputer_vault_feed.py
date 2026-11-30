#!/usr/bin/env python3
"""Private-tempfile regressions for the evidence-only Projects vault feed.

Run with ``python3 -m unittest discover -s scripts -p test_omputer_vault_feed.py``.
No test touches the installed vault, NAS, GPG, database, or session sources.
"""

import copy
import errno
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import unquote, urlsplit


MODULE_PATH = Path(__file__).with_name("omputer_vault_feed.py")
SPEC = importlib.util.spec_from_file_location("omputer_vault_feed_regression", MODULE_PATH)
feed = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = feed
SPEC.loader.exec_module(feed)

START = b"<!-- omputer-vault-feed:start -->"
END = b"<!-- omputer-vault-feed:end -->"
STATE = re.compile(r"<!-- omputer-vault-feed:state (\{.*?\}) -->")
ROOT_DOCS = ("README.md", "Proje-Haritasi.md", "Belge-Indeksi.md", "Notlar/Proje-Durumlari.md")


class VaultFeedSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="omputer-vault-feed-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / "Projects"
        self.control = self.root / "control"
        self.vault.mkdir(mode=0o700)
        self.control.mkdir(mode=0o700)
        self.roots = ("omputer/Raporlar", "appware/Raporlar", "Raporlar")
        (self.vault / "Notlar").mkdir(mode=0o700)
        for relative in self.roots:
            (self.vault / relative).mkdir(mode=0o700, parents=True)
        self.originals = {}
        for relative in (*ROOT_DOCS, *(root + "/README.md" for root in self.roots)):
            content = (
                "# Insan tarafindan yazilan belge\r\n\r\n"
                "Degistirme: özgün not; tarihsel analiz korunur.\r\n\r\n"
            ).encode("utf-8")
            self.put(relative, content)
            self.originals[relative] = content
        self.omputer_report = "omputer/Raporlar/2001-01-01-önceki çalışma.md"
        self.appware_old = "appware/Raporlar/2001-01-01-eski.md"
        self.appware_latest = "appware/Raporlar/2001-01-02-son çalışma.md"
        self.shared_report = "Raporlar/2001-01-03-vault.md"
        self.secret = "PRIVATE_REPORT_PROSE_8cf19e_do_not_summarize"
        for relative in (self.omputer_report, self.appware_old, self.appware_latest, self.shared_report):
            self.put(relative, ("# Untrusted prose\n\n" + self.secret + "\n").encode())
        self.config = {
            "vault_root": str(self.vault),
            "vault_report_roots": list(self.roots),
            "control_dir": str(self.control),
        }
        self.snapshot = {
            "version": 1,
            "counts": {
                "registered": 1, "archived": 0, "pruned": 0,
                "quarantining": 0, "quarantined": 0, "superseded": 0,
            },
            "queue": {"sets": 1, "bytes": 4096},
            "pending_unregistered": {"migration": 2, "update": 3},
            "recovery_confirmed": False,
            "archives": [{
                "id": "a" * 32, "kind": "migration", "status": "registered",
                "logical_bytes": 4096, "archive_bytes": None,
            }],
            "last_error_code": None,
        }

    def put(self, relative, content):
        path = self.vault / relative
        path.write_bytes(content)
        path.chmod(0o640)
        return path

    def document_paths(self):
        return [self.vault / name for name in (
            *ROOT_DOCS, *(root + "/README.md" for root in self.roots)
        ) if (self.vault / name).is_file()]

    def documents(self):
        return {str(path.relative_to(self.vault)): path.read_bytes() for path in self.document_paths()}

    def daily_paths(self):
        return list((self.vault / "omputer/Raporlar").glob("????-??-??-gunluk-arsiv-hazirligi.md"))

    def managed(self, path):
        data = path.read_bytes()
        self.assertEqual(data.count(START), 1, str(path))
        self.assertEqual(data.count(END), 1, str(path))
        return data.split(START, 1)[1].split(END, 1)[0].decode("utf-8")

    def unmanaged(self, path):
        data = path.read_bytes()
        begin = data.index(START)
        finish = data.index(END, begin) + len(END)
        return data[:begin] + data[finish:]

    def metadata(self, report):
        matches = STATE.findall(self.managed(report))
        self.assertEqual(len(matches), 1, "daily report needs one machine-readable actual outcome")
        return json.loads(matches[0])

    def linked_paths(self, path, managed=True):
        text = self.managed(path) if managed else path.read_text(encoding="utf-8")
        result = []
        for target in re.findall(r"\[[^\]]*\]\(([^)]+)\)", text):
            target = target.strip("<>")
            parsed = urlsplit(target)
            self.assertFalse(parsed.scheme, "feed must use local relative links")
            self.assertFalse(parsed.netloc)
            self.assertFalse(parsed.path.startswith("/"))
            self.assertNotIn(" ", parsed.path, "link paths must be percent-encoded")
            resolved = (path.parent / unquote(parsed.path)).resolve()
            self.assertTrue(resolved.is_relative_to(self.vault))
            self.assertTrue(resolved.is_file(), f"broken link in {path.name}: {target}")
            if parsed.fragment:
                headings = []
                for line in resolved.read_text(encoding="utf-8").splitlines():
                    match = re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", line)
                    if match:
                        label = re.sub(r"[^\w\s-]", "", match[1].lower())
                        headings.append(re.sub(r"\s", "-", label))
                self.assertIn(unquote(parsed.fragment), headings,
                              f"broken heading link in {path.name}: {target}")
            result.append(resolved)
        return result

    def prepare(self):
        prepared = feed.prepare(self.config, copy.deepcopy(self.snapshot))
        report = self.vault / prepared["report_relative"]
        self.assertTrue(report.is_file(), "prepare returned before its report existed")
        self.assertEqual(report.parent, self.vault / "omputer/Raporlar")
        self.assertRegex(report.name, r"^\d{4}-\d{2}-\d{2}-gunluk-arsiv-hazirligi\.md$")
        return prepared, report

    def assert_refused_without_doc_writes(self, config=None, snapshot=None):
        before = self.documents()
        existing_reports = {str(path): path.read_bytes() for path in self.daily_paths()}
        with self.assertRaises(feed.VaultFeedError):
            feed.prepare(config if config is not None else self.config,
                         copy.deepcopy(snapshot if snapshot is not None else self.snapshot))
        self.assertEqual(self.documents(), before)
        self.assertEqual({str(path): path.read_bytes() for path in self.daily_paths()}, existing_reports)

    def test_prepare_persists_pending_evidence_before_returning_ready(self):
        prepared, report = self.prepare()
        state = self.metadata(report)
        self.assertEqual(state["outcome"], "prepared")
        self.assertEqual(state["snapshot"], self.snapshot)
        self.assertEqual(state["report_id"], prepared["report_id"])
        self.assertEqual(state["run_id"], prepared["run_id"])
        self.assertEqual(stat.S_IMODE(report.stat().st_mode), 0o600)
        linked_docs = (*ROOT_DOCS, "omputer/Raporlar/README.md")
        for relative in linked_docs:
            self.assertIn(report, self.linked_paths(self.vault / relative), relative)

    def test_missing_links_are_fed_to_root_map_status_and_report_indexes(self):
        _, report = self.prepare()
        index = self.vault / "Belge-Indeksi.md"
        detected = {self.vault / relative for relative in (
            self.omputer_report, self.appware_old, self.appware_latest, self.shared_report
        )} | {report}
        self.assertTrue(detected.issubset(set(self.linked_paths(index))))
        map_links = set(self.linked_paths(self.vault / "Proje-Haritasi.md"))
        self.assertIn(report, map_links)
        self.assertIn(self.vault / self.appware_latest, map_links)
        self.assertIn(self.vault / self.shared_report, map_links)
        self.assertNotIn(self.vault / self.appware_old, map_links)
        for root in self.roots:
            expected = {path for path in detected if path.parent == self.vault / root}
            self.assertEqual(set(self.linked_paths(self.vault / root / "README.md")), expected)
        for path in self.document_paths():
            self.assertTrue(path.read_bytes().startswith(self.originals[str(path.relative_to(self.vault))]))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

    def test_optional_report_index_is_not_created_or_replaced(self):
        optional = self.vault / "appware/Raporlar/README.md"
        optional.unlink()
        project_readme = self.put("appware/README.md", b"# Source project README\nNever edit me.\n")
        before = project_readme.read_bytes()
        self.prepare()
        self.assertFalse(optional.exists())
        self.assertEqual(project_readme.read_bytes(), before)
        self.assertIn(self.vault / self.appware_latest,
                      self.linked_paths(self.vault / "Belge-Indeksi.md"))

    def test_manually_linked_reports_are_not_duplicated_in_managed_indexes(self):
        index = self.vault / "Belge-Indeksi.md"
        manual = b"\n[Human report](appware/Raporlar/2001-01-01-eski.md)\n"
        index.write_bytes(index.read_bytes() + manual)
        local_index = self.vault / "appware/Raporlar/README.md"
        local_manual = b"\n[Already indexed](2001-01-01-eski.md)\n"
        local_index.write_bytes(local_index.read_bytes() + local_manual)
        self.prepare()
        for path, human in ((index, manual), (local_index, local_manual)):
            self.assertIn(human, path.read_bytes())
            self.assertNotIn(self.vault / self.appware_old, self.linked_paths(path))
            self.assertIn(self.vault / self.appware_latest, self.linked_paths(path))

    def test_reference_and_wikilinks_already_in_human_index_are_not_duplicated(self):
        index = self.vault / "Belge-Indeksi.md"
        human = (
            "\n[Onceki rapor][prior]\n"
            "[prior]: omputer/Raporlar/2001-01-01-%C3%B6nceki%20%C3%A7al%C4%B1%C5%9Fma.md\n"
            "[[appware/Raporlar/2001-01-01-eski|Eski rapor]]\n"
        ).encode()
        index.write_bytes(index.read_bytes() + human)
        self.prepare()
        links = self.linked_paths(index)
        self.assertNotIn(self.vault / self.omputer_report, links)
        self.assertNotIn(self.vault / self.appware_old, links)
        self.assertIn(self.vault / self.appware_latest, links)
        self.assertIn(human, index.read_bytes())

    def test_existing_report_bodies_are_never_opened_by_the_feed(self):
        real_open = os.open
        forbidden_names = {Path(relative).name for relative in (
            self.omputer_report, self.appware_old, self.appware_latest, self.shared_report
        )}

        def guarded_open(path, *args, **kwargs):
            if Path(os.fsdecode(path)).name in forbidden_names:
                raise AssertionError("feed attempted to open existing report prose")
            return real_open(path, *args, **kwargs)

        with mock.patch.object(feed.os, "open", side_effect=guarded_open):
            prepared, report = self.prepare()
            feed.finish(self.config, prepared, copy.deepcopy(self.snapshot), "failed")
        self.assertEqual(self.metadata(report)["outcome"], "failed")
        self.assertIn(self.vault / self.appware_latest,
                      self.linked_paths(self.vault / "Belge-Indeksi.md"))

    def test_same_day_updates_preserve_all_human_bytes_and_one_managed_section(self):
        prepared, report = self.prepare()
        human_suffix = "\r\n## Sonradan insan notu\r\nElle düzenleme korunmalı.\r\n".encode()
        for path in (*self.document_paths(), report):
            path.write_bytes(path.read_bytes() + human_suffix)
        outside = {str(path): self.unmanaged(path) for path in (*self.document_paths(), report)}
        next_prepared, next_report = self.prepare()
        self.assertEqual(next_report, report)
        self.assertEqual(len(self.daily_paths()), 1)
        self.assertEqual(next_prepared["report_id"], prepared["report_id"])
        self.assertNotEqual(next_prepared["run_id"], prepared["run_id"])
        feed.finish(self.config, next_prepared, copy.deepcopy(self.snapshot), "failed")
        for path in (*self.document_paths(), report):
            self.managed(path)
            self.assertEqual(self.unmanaged(path), outside[str(path)])
        self.assertEqual(self.metadata(report)["outcome"], "failed")

    def test_same_day_history_retains_prior_run_and_stays_bounded(self):
        first, report = self.prepare()
        second, same_report = self.prepare()
        self.assertEqual(same_report, report)
        state = self.metadata(report)
        self.assertIn(first["run_id"], json.dumps(state["history"]))
        self.assertEqual(state["run_id"], second["run_id"])
        for _ in range(18):
            latest, latest_report = self.prepare()
            self.assertEqual(latest_report, report)
        state = self.metadata(report)
        self.assertLessEqual(len(state["history"]), 16)
        self.assertEqual(state["run_id"], latest["run_id"])
        self.assertEqual(len(self.daily_paths()), 1)

    def test_finish_records_actual_success_snapshot_and_refreshes_root_status(self):
        prepared, report = self.prepare()
        final = copy.deepcopy(self.snapshot)
        final["counts"].update(registered=0, archived=1)
        final["queue"] = {"sets": 0, "bytes": 0}
        final["pending_unregistered"] = {"migration": 0, "update": 0}
        final["recovery_confirmed"] = True
        final["archives"][0].update(status="archived", archive_bytes=2048)
        root_before = self.managed(self.vault / "README.md")
        feed.finish(self.config, prepared, final, "success")
        state = self.metadata(report)
        self.assertEqual(state["outcome"], "success")
        self.assertEqual(state["snapshot"], final)
        self.assertEqual(state["report_id"], prepared["report_id"])
        self.assertNotEqual(self.managed(self.vault / "README.md"), root_before)
        self.assertIn(report, self.linked_paths(self.vault / "README.md"))

    def test_finish_failure_preserves_pending_counts_and_safe_error_code(self):
        prepared, report = self.prepare()
        failed = copy.deepcopy(self.snapshot)
        failed["last_error_code"] = "nas_unavailable"
        feed.finish(self.config, prepared, failed, "failed")
        state = self.metadata(report)
        self.assertEqual(state["outcome"], "failed")
        self.assertEqual(state["snapshot"], failed)
        self.assertEqual(state["snapshot"]["queue"]["sets"], 1)

    def test_finish_refuses_forged_report_identity_without_overwrite(self):
        prepared, report = self.prepare()
        before = report.read_bytes()
        forged = dict(prepared, report_id="f" * 32)
        with self.assertRaises(feed.VaultFeedError):
            feed.finish(self.config, forged, copy.deepcopy(self.snapshot), "success")
        self.assertEqual(report.read_bytes(), before)
        forged = dict(prepared, report_relative=self.appware_latest)
        target_before = (self.vault / self.appware_latest).read_bytes()
        with self.assertRaises(feed.VaultFeedError):
            feed.finish(self.config, forged, copy.deepcopy(self.snapshot), "success")
        self.assertEqual((self.vault / self.appware_latest).read_bytes(), target_before)

    def test_only_explicit_dated_regular_reports_are_indexed_without_copying_prose(self):
        canary = "PRIVATE_SOURCE_LOG_17dca1"
        excluded = (
            "appware/Raporlar/.2001-01-01-hidden.md",
            "appware/Raporlar/template.md",
            "appware/Raporlar/2001-01-01-not-markdown.txt",
            "appware/Raporlar/nested/2001-01-01-nested.md",
            "appware/src/2001-01-01-code.md",
            "cv/Raporlar/2001-01-01-personal.md",
            ".obsidian/2001-01-01-private.md",
            "private-backups/2001-01-01-backup.md",
        )
        for relative in excluded:
            path = self.vault / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(canary, encoding="utf-8")
        linked = self.vault / "appware/Raporlar/2001-01-04-linked.md"
        linked.symlink_to(self.vault / "cv/Raporlar/2001-01-01-personal.md")
        fifo = self.vault / "appware/Raporlar/2001-01-05-pipe.md"
        os.mkfifo(fifo, mode=0o600)
        _, report = self.prepare()
        all_links = set()
        for path in (*self.document_paths(), report):
            managed = self.managed(path)
            self.assertNotIn(self.secret, managed)
            self.assertNotIn(canary, managed)
            self.assertNotIn(str(self.root), managed)
            all_links.update(self.linked_paths(path))
        for relative in excluded:
            self.assertNotIn(self.vault / relative, all_links)
        self.assertNotIn(linked, all_links)
        self.assertNotIn(fifo, all_links)
        self.assertIn(self.secret, (self.vault / self.appware_latest).read_text())

    def test_missing_core_document_fails_before_any_report_or_index_write(self):
        for relative in ROOT_DOCS:
            with self.subTest(relative=relative):
                path = self.vault / relative
                original = path.read_bytes()
                path.unlink()
                try:
                    self.assert_refused_without_doc_writes()
                finally:
                    self.put(relative, original)

    def test_malformed_or_duplicate_managed_markers_fail_closed(self):
        path = self.vault / "Belge-Indeksi.md"
        original = path.read_bytes()
        malformed = (
            START,
            END,
            END + b"\n" + START,
            START + b"\nx\n" + START + b"\ny\n" + END,
            START + END + START + END,
        )
        for markers in malformed:
            with self.subTest(markers=markers):
                path.write_bytes(original + markers + b"\n")
                self.assert_refused_without_doc_writes()
        path.write_bytes(original)

    def test_unsafe_configured_roots_refuse_without_writes(self):
        unsafe = (
            "../outside/Raporlar", "/tmp/Raporlar", "appware/src", "cv/Raporlar",
            "CV/Raporlar", ".hidden/Raporlar", "appware/nested/Raporlar",
            "appware/Raporlar/..", "appware//Raporlar", "appware/./Raporlar",
        )
        for root in unsafe:
            with self.subTest(root=root):
                config = dict(self.config, vault_report_roots=["omputer/Raporlar", root])
                self.assert_refused_without_doc_writes(config)
        self.assert_refused_without_doc_writes(dict(
            self.config, vault_report_roots=["omputer/Raporlar", "omputer/Raporlar"]
        ))
        self.assert_refused_without_doc_writes(dict(
            self.config, vault_report_roots=["appware/Raporlar"]
        ))

    def test_symlink_vault_root_and_report_root_ancestor_are_refused(self):
        alias = self.root / "vault-alias"
        alias.symlink_to(self.vault, target_is_directory=True)
        self.assert_refused_without_doc_writes(dict(self.config, vault_root=str(alias)))
        project = self.vault / "appware"
        moved = self.root / "appware-real"
        project.rename(moved)
        project.symlink_to(moved, target_is_directory=True)
        self.assert_refused_without_doc_writes()

    def test_symlink_and_hardlinked_destinations_never_modify_their_targets(self):
        target = self.root / "outside.md"
        target.write_bytes(b"PRIVATE untouched destination\n")
        path = self.vault / "Belge-Indeksi.md"
        original = path.read_bytes()
        for kind in ("symlink", "hardlink"):
            with self.subTest(kind=kind):
                path.unlink()
                if kind == "symlink":
                    path.symlink_to(target)
                else:
                    os.link(target, path)
                self.assert_refused_without_doc_writes()
                self.assertEqual(target.read_bytes(), b"PRIVATE untouched destination\n")
                path.unlink()
                self.put("Belge-Indeksi.md", original)

    def test_symlink_optional_report_index_is_not_silently_skipped(self):
        target = self.root / "outside-index.md"
        target.write_bytes(b"Human index outside vault\n")
        path = self.vault / "appware/Raporlar/README.md"
        path.unlink()
        path.symlink_to(target)
        self.assert_refused_without_doc_writes()
        self.assertEqual(target.read_bytes(), b"Human index outside vault\n")

    def test_read_only_destination_is_refused_without_permission_broadening(self):
        path = self.vault / "Belge-Indeksi.md"
        path.chmod(0o400)
        self.assert_refused_without_doc_writes()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400)

    def test_atomic_write_permission_failure_is_not_reported_as_ready(self):
        before = self.documents()
        with mock.patch.object(feed, "_atomic_write", side_effect=PermissionError(errno.EACCES, "isolated fault")):
            with self.assertRaises((feed.VaultFeedError, PermissionError)):
                feed.prepare(self.config, copy.deepcopy(self.snapshot))
        self.assertEqual(self.documents(), before)
        self.assertEqual(self.daily_paths(), [])

    def test_preflight_detects_late_edit_before_publishing_any_document(self):
        real_commit = feed._commit
        before = self.documents()
        target = self.vault / "Belge-Indeksi.md"
        human = before["Belge-Indeksi.md"] + b"\nHUMAN preflight save\n"

        def racing_commit(vault, changes, originals):
            target.write_bytes(human)
            return real_commit(vault, changes, originals)

        with mock.patch.object(feed, "_commit", side_effect=racing_commit):
            with self.assertRaises(feed.VaultFeedError):
                feed.prepare(self.config, copy.deepcopy(self.snapshot))
        before["Belge-Indeksi.md"] = human
        self.assertEqual(self.documents(), before)
        self.assertEqual(self.daily_paths(), [])

    def test_concurrent_human_edit_aborts_and_never_rolls_it_back(self):
        real_write = feed._atomic_write
        edited = {}

        def racing_write(vault, relative, original, content):
            if original is not None and not edited:
                path = self.vault / relative
                human = path.read_bytes() + b"\nHUMAN concurrent save must survive\n"
                path.write_bytes(human)
                edited["path"] = path
                edited["bytes"] = human
            return real_write(vault, relative, original, content)

        with mock.patch.object(feed, "_atomic_write", side_effect=racing_write):
            with self.assertRaises(feed.VaultFeedError):
                feed.prepare(self.config, copy.deepcopy(self.snapshot))
        self.assertTrue(edited, "race injection did not reach an existing document")
        self.assertEqual(edited["path"].read_bytes(), edited["bytes"])

    def test_unmanaged_daily_filename_collision_is_never_adopted(self):
        prepared, report = self.prepare()
        human = b"# Human daily note, not a managed archive report\n"
        report.write_bytes(human)
        before = self.documents()
        with self.assertRaises(feed.VaultFeedError):
            feed.prepare(self.config, copy.deepcopy(self.snapshot))
        self.assertEqual(report.read_bytes(), human)
        self.assertEqual(self.documents(), before)
        with self.assertRaises(feed.VaultFeedError):
            feed.finish(self.config, prepared, copy.deepcopy(self.snapshot), "failed")
        self.assertEqual(report.read_bytes(), human)

    def test_untrusted_snapshot_content_is_rejected_not_copied(self):
        variants = []
        raw = copy.deepcopy(self.snapshot)
        raw["archives"][0]["source"] = "/private/session/database.sqlite"
        variants.append(raw)
        raw = copy.deepcopy(self.snapshot)
        raw["last_error_code"] = "private message body /private/session"
        variants.append(raw)
        raw = copy.deepcopy(self.snapshot)
        raw["queue"]["sets"] = -1
        variants.append(raw)
        raw = copy.deepcopy(self.snapshot)
        raw["recovery_confirmed"] = "yes"
        variants.append(raw)
        for snapshot in variants:
            with self.subTest(snapshot=snapshot):
                self.assert_refused_without_doc_writes(snapshot=snapshot)


if __name__ == "__main__":
    unittest.main()
