#!/usr/bin/env python3
"""Bounded, local Markdown metadata feed before NAS archive/prune.

Only explicitly configured, direct Raporlar directories are enumerated. Report
prose is not read or summarized. Existing human bytes outside our marked blocks
are never rewritten. Each operation takes its own short-lived private flock;
callers must keep their archive lock across prepare, transfer, and finish.
"""

import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import posixpath
import re
import stat
import uuid
from urllib.parse import quote, unquote, urlsplit

START = b"<!-- omputer-vault-feed:start -->"
END = b"<!-- omputer-vault-feed:end -->"
STATE_PREFIX = "<!-- omputer-vault-feed:state "
MODULE = "omputer_vault_feed.py"
ROOT_DOCS = ("README.md", "Proje-Haritasi.md", "Notlar/Proje-Durumlari.md", "Belge-Indeksi.md")
STATES = ("registered", "archived", "pruned", "quarantining", "quarantined", "superseded")
LOCAL_FILESYSTEMS = {"xfs", "ext4", "ext3", "ext2", "btrfs", "tmpfs", "overlay", "zfs", "f2fs", "reiserfs", "jfs", "ramfs", "bcachefs"}
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_REPORTS = 4096
MAX_ENTRIES = 16384
MAX_HISTORY = 16
NOFOLLOW = os.O_NOFOLLOW | os.O_CLOEXEC
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW
ID = re.compile(r"[0-9a-f]{32}\Z")
DATED = re.compile(r"(\d{4}-\d{2}-\d{2})-(.+)\.md\Z")
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00\Z")


class VaultFeedError(Exception):
    """Safe failure: codes/messages deliberately contain no paths or prose."""

    def __init__(self, code, message="Vault feed safety check failed"):
        super().__init__(message)
        self.code = code
        self.message = message


def _fail(code):
    raise VaultFeedError(code)


def _absolute(value):
    if not isinstance(value, str) or not value.startswith("/") or value == "/" or value != os.path.normpath(value):
        _fail("invalid_config")
    if any(part in ("", ".", "..") for part in value[1:].split("/")) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        _fail("unsafe_path")
    try:
        value.encode("utf-8")
    except UnicodeError:
        _fail("unsafe_path")
    return value


def _parts(value):
    if not isinstance(value, str) or not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        _fail("unsafe_path")
    parts = value.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") or p.casefold() == "cv" for p in parts):
        _fail("unsafe_path")
    try:
        value.encode("utf-8")
    except UnicodeError:
        _fail("unsafe_path")
    return parts


def _under(path, root):
    return path == root or root == "/" or path.startswith(root + "/")


def _local_filesystem(path, observed=None):
    records = []
    with open("/proc/self/mountinfo", encoding="utf-8") as stream:
        for line in stream:
            before, after = line.rstrip("\n").split(" - ", 1)
            left, right = before.split(), after.split()
            point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), left[4])
            if _under(path, point):
                records.append((len(point), right[0], left[2]))
    if not records:
        _fail("unsafe_local_filesystem")
    _, filesystem, device = max(records, key=lambda row: row[0])
    if filesystem not in LOCAL_FILESYSTEMS:
        _fail("unsafe_local_filesystem")
    if observed is not None and device != f"{os.major(observed.st_dev)}:{os.minor(observed.st_dev)}":
        _fail("unsafe_local_filesystem")


def _open_dir(path):
    _absolute(path)
    fd = os.open("/", DIRECTORY)
    current = ""
    try:
        for part in path.split("/")[1:]:
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
            current += "/" + part
            _local_filesystem(current, os.fstat(fd))
        return fd
    except BaseException:
        os.close(fd)
        raise


def _identity(value):
    return tuple(getattr(value, key) for key in ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns"))


def _regular(value):
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1 or value.st_uid != os.geteuid() or not value.st_mode & stat.S_IRUSR:
        _fail("unsafe_file")


def _read_fd(fd):
    chunks = []
    total = 0
    while True:
        chunk = os.read(fd, min(65536, MAX_FILE_BYTES + 1 - total))
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        total += len(chunk)
        if total > MAX_FILE_BYTES:
            _fail("file_too_large")


def _config(config):
    if not isinstance(config, dict):
        _fail("invalid_config")
    root = _absolute(config.get("vault_root"))
    control = _absolute(config.get("control_dir"))
    if _under(control, root) or _under(root, control):
        _fail("invalid_config")
    roots = config.get("vault_report_roots")
    if not isinstance(roots, list) or not roots or len(roots) > 64 or len(set(roots)) != len(roots):
        _fail("invalid_config")
    for relative in roots:
        parts = _parts(relative)
        if parts[-1] != "Raporlar" or len(parts) not in (1, 2):
            _fail("invalid_config")
    if len({r.casefold() for r in roots}) != len(roots) or "omputer/Raporlar" not in roots:
        _fail("invalid_config")
    return root, control, tuple(roots)


def _number(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def _snapshot(snapshot):
    expected = {"version", "counts", "queue", "pending_unregistered", "recovery_confirmed", "archives", "last_error_code"}
    if not isinstance(snapshot, dict) or set(snapshot) != expected or type(snapshot["version"]) is not int or snapshot["version"] != 1:
        _fail("invalid_snapshot")
    for key, fields in (("counts", STATES), ("queue", ("sets", "bytes")), ("pending_unregistered", ("migration", "update"))):
        value = snapshot[key]
        if not isinstance(value, dict) or set(value) != set(fields) or not all(_number(v) for v in value.values()):
            _fail("invalid_snapshot")
    if type(snapshot["recovery_confirmed"]) is not bool:
        _fail("invalid_snapshot")
    error = snapshot["last_error_code"]
    if error is not None and (not isinstance(error, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", error)):
        _fail("invalid_snapshot")
    archives = snapshot["archives"]
    if not isinstance(archives, list) or len(archives) > MAX_REPORTS:
        _fail("invalid_snapshot")
    identifiers = set()
    for item in archives:
        if not isinstance(item, dict) or set(item) != {"id", "kind", "status", "logical_bytes", "archive_bytes"}:
            _fail("invalid_snapshot")
        if not isinstance(item["id"], str) or not ID.fullmatch(item["id"]) or item["id"] in identifiers:
            _fail("invalid_snapshot")
        identifiers.add(item["id"])
        if item["kind"] not in ("migration", "update") or item["status"] not in STATES or not _number(item["logical_bytes"]):
            _fail("invalid_snapshot")
        if item["archive_bytes"] is not None and not _number(item["archive_bytes"]):
            _fail("invalid_snapshot")
    # Detach callers' mutable structures and forbid non-JSON evidence.
    return json.loads(json.dumps(snapshot, sort_keys=True))


class _Vault:
    def __init__(self, root, roots):
        self.root = root
        self.roots = roots
        self.fd = _open_dir(root)
        self.directory_ids = {}
        self._remember("", self.fd)

    def close(self):
        os.close(self.fd)

    def _remember(self, relative, fd):
        observed = os.fstat(fd)
        identity = (observed.st_dev, observed.st_ino)
        if relative in self.directory_ids and self.directory_ids[relative] != identity:
            _fail("concurrent_edit")
        self.directory_ids[relative] = identity

    def directory(self, relative=""):
        # Rewalk from / as well: a renamed vault ancestor cannot redirect writes.
        root = _open_dir(self.root)
        try:
            self._remember("", root)
            current = ""
            for part in (_parts(relative) if relative else []):
                child = os.open(part, DIRECTORY, dir_fd=root)
                os.close(root)
                root = child
                current = posixpath.join(current, part)
                self._remember(current, root)
                _local_filesystem(self.root + "/" + current, os.fstat(root))
            return root
        except BaseException:
            os.close(root)
            raise

    @contextlib.contextmanager
    def parent(self, relative):
        _parts(relative)
        parent, name = posixpath.split(relative)
        fd = self.directory(parent)
        try:
            yield fd, name
        finally:
            os.close(fd)

    def read(self, relative, optional=False):
        with self.parent(relative) as (parent, name):
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | NOFOLLOW, dir_fd=parent)
            except FileNotFoundError:
                if optional:
                    return None
                _fail("missing_document")
            try:
                original = os.fstat(fd)
                _regular(original)
                _local_filesystem(self.root + "/" + relative, original)
                if original.st_size > MAX_FILE_BYTES:
                    _fail("file_too_large")
                data = _read_fd(fd)
                data.decode("utf-8")
                after = os.fstat(fd)
                named = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if _identity(original) != _identity(after) or _identity(original) != _identity(named):
                    _fail("concurrent_edit")
                return {"stat": _identity(original), "digest": hashlib.sha256(data).digest(), "data": data, "mode": stat.S_IMODE(original.st_mode)}
            finally:
                os.close(fd)

    def check(self, relative, original):
        current = self.read(relative, optional=original is None)
        if original is None:
            if current is not None:
                _fail("concurrent_edit")
        elif current is None or current["stat"] != original["stat"] or current["digest"] != original["digest"]:
            _fail("concurrent_edit")


@contextlib.contextmanager
def _locked(control):
    fd = _open_dir(control)
    lock = None
    try:
        observed = os.fstat(fd)
        if observed.st_uid != os.geteuid() or observed.st_mode & 0o077:
            _fail("unsafe_control")
        lock = os.open("vault-feed.lock", os.O_RDWR | os.O_CREAT | os.O_NONBLOCK | NOFOLLOW, 0o600, dir_fd=fd)
        observed = os.fstat(lock)
        _regular(observed)
        if observed.st_mode & 0o077:
            _fail("unsafe_control")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _fail("busy")
        named = os.stat("vault-feed.lock", dir_fd=fd, follow_symlinks=False)
        if (named.st_dev, named.st_ino) != (observed.st_dev, observed.st_ino):
            _fail("unsafe_control")
        yield
    finally:
        if lock is not None:
            os.close(lock)
        os.close(fd)


def _block(data):
    starts, ends = data.count(START), data.count(END)
    if data.count(b"<!-- omputer-vault-feed:start") != starts or data.count(b"<!-- omputer-vault-feed:end") != ends:
        _fail("invalid_markers")
    if starts == ends == 0:
        return None
    if starts != 1 or ends != 1:
        _fail("invalid_markers")
    first, last = data.index(START), data.index(END)
    if last < first:
        _fail("invalid_markers")
    # Markers must occupy their own lines, not hide inside prose or code.
    if first and data[first - 1:first] != b"\n":
        _fail("invalid_markers")
    if data[first + len(START):first + len(START) + 1] not in (b"\r", b"\n") or (last and data[last - 1:last] != b"\n"):
        _fail("invalid_markers")
    end = last + len(END)
    if end < len(data) and data[end:end + 1] not in (b"\r", b"\n"):
        _fail("invalid_markers")
    return first, end


def _outside(data):
    block = _block(data)
    return data if block is None else data[:block[0]] + data[block[1]:]


def _managed(data, body):
    replacement = START + b"\n" + body.encode("utf-8") + b"\n" + END
    block = _block(data)
    if block is None:
        separator = b"\n\n" if data and not data.endswith(b"\n") else b"\n"
        return data + separator + replacement + b"\n"
    return data[:block[0]] + replacement + data[block[1]:]


def _label(value):
    # Entity-escape punctuation so arbitrary filenames cannot become Markdown.
    # Keep the filename spelling: this is metadata, not a semantic title.
    return "".join(c if c.isalnum() or c in " .-" else "&#" + str(ord(c)) + ";" for c in value)


def _link(document, target, label=None, anchor=None):
    relative = posixpath.relpath(target, posixpath.dirname(document) or ".")
    url = quote(relative, safe="/-._~")
    if anchor:
        url += "#" + anchor
    return "[" + (label if label is not None else _label(posixpath.basename(target)[:-3])) + "](" + url + ")"


def _manual_targets(document, data):
    text = _outside(data).decode("utf-8")
    raw_targets = re.findall(r"\[[^\]\n]*\]\(<?([^\s)>]+)>?(?:\s+[^)]*)?\)", text)
    raw_targets += re.findall(r"(?m)^\s*\[[^\]\n]+\]:\s*<?([^\s>]+)", text)
    raw_targets += [part.split("|", 1)[0] for part in re.findall(r"\[\[([^\]\n]+)\]\]", text)]
    result = set()
    for raw in raw_targets:
        parsed = urlsplit(raw)
        if parsed.scheme or parsed.netloc or not parsed.path:
            continue
        path = unquote(parsed.path)
        if path.startswith("/"):
            continue
        target = posixpath.normpath(posixpath.join(posixpath.dirname(document), path))
        if not target.startswith("../"):
            result.add(target)
            if not target.endswith(".md"):
                result.add(target + ".md")
    return result


def _scan(vault):
    reports = []
    evidence = {}
    entry_count = 0
    for root in vault.roots:
        fd = vault.directory(root)
        try:
            # No recursion, no reading dated report bodies or frontmatter.
            names = []
            with os.scandir(fd) as entries:
                for entry in entries:
                    entry_count += 1
                    if entry_count > MAX_ENTRIES:
                        _fail("too_many_reports")
                    names.append(entry.name)
            for name in sorted(names):
                match = DATED.fullmatch(name)
                if not match:
                    continue
                try:
                    datetime.date.fromisoformat(match[1])
                except ValueError:
                    continue
                _parts(name)
                observed = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(observed.st_mode):
                    # Never follow source symlinks or inspect special files.
                    continue
                _regular(observed)
                if observed.st_size > MAX_FILE_BYTES:
                    _fail("file_too_large")
                relative = root + "/" + name
                _local_filesystem(vault.root + "/" + relative, observed)
                reports.append({"relative": relative, "root": root, "date": match[1], "label": _label(name[:-3])})
                evidence[relative] = _identity(observed)
                if len(reports) > MAX_REPORTS:
                    _fail("too_many_reports")
        finally:
            os.close(fd)
    reports.sort(key=lambda item: (item["date"], item["relative"]), reverse=True)
    return reports, evidence


def _check_reports(vault, evidence):
    for relative, expected in evidence.items():
        with vault.parent(relative) as (parent, name):
            observed = os.stat(name, dir_fd=parent, follow_symlinks=False)
            _regular(observed)
            _local_filesystem(vault.root + "/" + relative, observed)
            if _identity(observed) != expected:
                _fail("concurrent_edit")


def _state(data, date):
    block = _block(data)
    if block is None:
        _fail("unmanaged_daily_report")
    text = data[block[0]:block[1]].decode("utf-8")
    matches = re.findall(re.escape(STATE_PREFIX) + r"(\{[^\n]*\}) -->", text)
    if len(matches) != 1:
        _fail("invalid_daily_report")
    try:
        value = json.loads(matches[0])
    except (ValueError, RecursionError):
        _fail("invalid_daily_report")
    fields = {"module", "version", "date", "report_id", "run_id", "outcome", "updated_at", "snapshot", "history"}
    if not isinstance(value, dict) or set(value) != fields or value["module"] != MODULE or type(value["version"]) is not int or value["version"] != 1 or value["date"] != date:
        _fail("invalid_daily_report")
    for key in ("report_id", "run_id"):
        if not isinstance(value[key], str) or not ID.fullmatch(value[key]):
            _fail("invalid_daily_report")
    if value["outcome"] not in ("prepared", "success", "failed") or not isinstance(value["updated_at"], str) or not STAMP.fullmatch(value["updated_at"]):
        _fail("invalid_daily_report")
    value["snapshot"] = _snapshot(value["snapshot"])
    history = value["history"]
    if not isinstance(history, list) or not history or len(history) > MAX_HISTORY:
        _fail("invalid_daily_report")
    for item in history:
        if not isinstance(item, dict) or set(item) != {"run_id", "outcome", "updated_at", "queue_sets", "queue_bytes"}:
            _fail("invalid_daily_report")
        if not isinstance(item["run_id"], str) or not ID.fullmatch(item["run_id"]) or item["outcome"] not in ("prepared", "success", "failed"):
            _fail("invalid_daily_report")
        if not isinstance(item["updated_at"], str) or not STAMP.fullmatch(item["updated_at"]) or not _number(item["queue_sets"]) or not _number(item["queue_bytes"]):
            _fail("invalid_daily_report")
    return value


def _daily_body(state):
    snapshot = state["snapshot"]
    outcome = state["outcome"]
    descriptions = {
        "prepared": "Hazirlik tamamlandi; bu asamada NAS aktarimi veya budama henuz yapilmadi. Bu kayit aktarim kaniti degildir.",
        "success": "NAS arsiv komutu basariyla dondu. Asagidaki sayilar komut sonrasi makbuz durumudur; her kuyruk ogesinin aktarildigi varsayilmaz.",
        "failed": "NAS arsiv islemi basarisiz oldu. Kismi aktarim veya budama olmus olabilir; basari varsayilmaz.",
    }
    lines = ["## Arsiv durumu", "", "Bu bolum yalnizca omputer_vault_feed.py tarafindan yonetilir.", "", "Outcome: `" + outcome + "`", "", descriptions[outcome], "", "Guncelleme (UTC): `" + state["updated_at"] + "`", "", "### Olculen makbuz metaverisi", "", "| Durum | Sayi |", "| --- | ---: |"]
    lines.extend("| " + key + " | " + str(snapshot["counts"][key]) + " |" for key in STATES)
    lines.extend(["", f"Kuyruk: {snapshot['queue']['sets']} set, {snapshot['queue']['bytes']} bayt.", f"Kayitsiz aday: migration={snapshot['pending_unregistered']['migration']}, update={snapshot['pending_unregistered']['update']}.", "Kurtarma onayi: `" + str(snapshot["recovery_confirmed"]).lower() + "`.", "Son hata kodu: `" + (snapshot["last_error_code"] or "none") + "`.", "", "Kalan is: yukaridaki kuyruk ve kayitsiz aday sayilari sifir degilse is surmektedir. `registered` makbuzu aktarim kaniti degildir. Kurtarma onayi yoksa budama engelli kalabilir.", "", "Sayilar ve arsiv tablosu birikimli makbuz katalogudur; bu calismada yeni aktarilan set sayisi degildir.", "", "### Arsiv makbuzlari", "", "| Kimlik | Tur | Durum | Mantiksal bayt | Arsiv bayti |", "| --- | --- | --- | ---: | ---: |"])
    for item in snapshot["archives"]:
        size = "—" if item["archive_bytes"] is None else str(item["archive_bytes"])
        lines.append(f"| `{item['id']}` | {item['kind']} | {item['status']} | {item['logical_bytes']} | {size} |")
    lines.extend(["", "### Sinirli gun ici islem gecmisi", "", f"En fazla {MAX_HISTORY} son olay tutulur; bu metaveri bir urun tamamlama analizi degildir.", "", "| Zaman (UTC) | Islem kimligi | Sonuc | Kuyruk seti | Kuyruk bayti |", "| --- | --- | --- | ---: | ---: |"])
    for item in state["history"]:
        lines.append(f"| {item['updated_at']} | `{item['run_id']}` | {item['outcome']} | {item['queue_sets']} | {item['queue_bytes']} |")
    lines.extend(["", "Rapor dosyalari vault icinde kalir; oturum/mesaj/DB icerigi okunmaz, model cagrisi yapilmaz.", "", STATE_PREFIX + json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + " -->"])
    return "\n".join(lines)


def _table(document, reports):
    rows = ["| Tarih | Rapor (yalnizca dosya adi) |", "| --- | --- |"]
    rows.extend("| " + item["date"] + " | " + _link(document, item["relative"], item["label"]) + " |" for item in reports)
    if not reports:
        rows.append("| — | Elle baglanmamis tarihli rapor yok. |")
    return "\n".join(rows)


def _index_body(document, reports, daily, state, original):
    heading = "## Otomatik arsiv metaverisi"
    current = _link(document, daily, "Gunluk arsiv hazirligi", "arsiv-durumu")
    summary = f"{current} — `{state['outcome']}`; kuyruk {state['snapshot']['queue']['sets']} set / {state['snapshot']['queue']['bytes']} bayt."
    disclaimer = "Bu besleme yalnizca tarih/dosya adi ve makbuz metaverisidir; rapor icerigi veya proje tamamlanmasi hakkinda sonuc cikarmaz."
    if document == "README.md":
        return "\n\n".join((heading, summary, disclaimer))
    if document == "Notlar/Proje-Durumlari.md":
        return "\n\n".join(("## Gunluk arsiv metaverisi (ayri otomatik besleme)", summary, "Tarihsel proje analizleri degistirilmez. " + disclaimer))
    if document == "Proje-Haritasi.md":
        latest = {}
        for item in reports:
            latest.setdefault(item["root"], item)
        chosen = [latest[root] for root in sorted(latest)]
        return "\n\n".join((heading, summary, "Her izinli rapor dizininin dosya tarihine gore son raporu; anlamsal durum ozeti degildir.", _table(document, chosen), disclaimer))
    manual = _manual_targets(document, original)
    filtered = [item for item in reports if item["relative"] not in manual]
    if document == "Belge-Indeksi.md":
        note = f"Algilanan tarihli rapor: {len(reports)}. Elle bagli olanlar haric bu otomatik beslemedeki bag: {len(filtered)}. Elle yonetilen tarihsel anlamsal indeksin sayimi veya yerine gecen bir analiz degildir."
    else:
        note = f"Bu dizinde algilanan tarihli rapor: {len(reports)}; elle bagli olmayan otomatik bag: {len(filtered)}."
    return "\n\n".join((heading, note, _table(document, filtered), disclaimer))


def _validate_links(vault, changes, reports, daily):
    known = {item["relative"] for item in reports}
    for document, content in changes.items():
        if len(content) > MAX_FILE_BYTES:
            _fail("file_too_large")
        content.decode("utf-8")
        block = _block(content)
        if block is None:
            _fail("invalid_markers")
        body = content[block[0]:block[1]].decode("utf-8")
        for target in re.findall(r"\[[^\]\n]*\]\(([^\s)]+)\)", body):
            parsed = urlsplit(target)
            if parsed.scheme or parsed.netloc or parsed.query or parsed.path.startswith("/"):
                _fail("invalid_link")
            relative = posixpath.normpath(posixpath.join(posixpath.dirname(document), unquote(parsed.path)))
            if relative not in known:
                _fail("invalid_link")
            if parsed.fragment and (relative != daily or parsed.fragment != "arsiv-durumu"):
                _fail("invalid_anchor")
            if relative == daily:
                target_content = changes.get(daily)
                if target_content is None:
                    target_content = vault.read(daily)["data"]
                headings = []
                for line in target_content.decode("utf-8").splitlines():
                    match = re.match(r"^#{1,6}\s+(.+?)(?:\s+#+)?\s*$", line)
                    if match:
                        slug = re.sub(r"[^\w\- ]", "", match[1].casefold()).replace(" ", "-")
                        headings.append(slug)
                if headings.count("arsiv-durumu") != 1:
                    _fail("invalid_anchor")


def _atomic_write(vault, relative, original, content):
    """Recheck immediately before publication; never roll back a human edit."""
    if original is not None and not original["mode"] & stat.S_IWUSR:
        _fail("readonly_document")
    vault.check(relative, original)
    with vault.parent(relative) as (parent, name):
        temporary = ".omputer-vault-feed-" + uuid.uuid4().hex
        fd = None
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600, dir_fd=parent)
            view = memoryview(content)
            while view:
                count = os.write(fd, view)
                if count <= 0:
                    _fail("write_failed")
                view = view[count:]
            os.fchmod(fd, original["mode"] if original is not None else 0o600)
            os.fsync(fd)
            expected = _identity(os.fstat(fd))
            vault.check(relative, original)
            # Re-open parents just before rename, detecting replaced directories.
            check_parent = vault.directory(posixpath.dirname(relative))
            try:
                if (os.fstat(parent).st_dev, os.fstat(parent).st_ino) != (os.fstat(check_parent).st_dev, os.fstat(check_parent).st_ino):
                    _fail("concurrent_edit")
                vault.check(relative, original)
                if original is None:
                    # link+unlink is the portable atomic no-clobber publication.
                    os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                    os.unlink(temporary, dir_fd=parent)
                else:
                    os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            finally:
                os.close(check_parent)
            published = vault.read(relative)
            # ctime changes during rename/link, but inode, contents and mode must agree.
            if published["stat"][:5] != expected[:5] or published["data"] != content or published["stat"][5] != 1:
                _fail("write_verification_failed")
        finally:
            if fd is not None:
                os.close(fd)
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass


def _commit(vault, changes, originals):
    # Check every input before the first mutation, not just files being written.
    for relative, original in originals.items():
        if original is not None and relative in changes and original["data"] != changes[relative] and not original["mode"] & stat.S_IWUSR:
            _fail("readonly_document")
        vault.check(relative, original)
    for relative, content in changes.items():
        original = originals[relative]
        if original is not None and original["data"] == content:
            continue
        _atomic_write(vault, relative, original, content)


def _operate(config, snapshot, prepared=None, outcome="prepared"):
    root, control, roots = _config(config)
    snapshot = _snapshot(snapshot)
    with _locked(control):
        vault = _Vault(root, roots)
        try:
            if prepared is None:
                date = datetime.date.today().isoformat()
                daily = f"omputer/Raporlar/{date}-gunluk-arsiv-hazirligi.md"
            else:
                if not isinstance(prepared, dict) or set(prepared) != {"version", "report_relative", "report_id", "run_id"} or type(prepared["version"]) is not int or prepared["version"] != 1:
                    _fail("invalid_prepared")
                daily = prepared["report_relative"]
                if not isinstance(daily, str) or not re.fullmatch(r"omputer/Raporlar/\d{4}-\d{2}-\d{2}-gunluk-arsiv-hazirligi\.md", daily):
                    _fail("invalid_prepared")
                date = posixpath.basename(daily)[:10]
                datetime.date.fromisoformat(date)
                if any(not isinstance(prepared[key], str) or not ID.fullmatch(prepared[key]) for key in ("report_id", "run_id")):
                    _fail("invalid_prepared")
            originals = {relative: vault.read(relative) for relative in ROOT_DOCS}
            for report_root in roots:
                fd = vault.directory(report_root)
                os.close(fd)
                index = report_root + "/README.md"
                original = vault.read(index, optional=True)
                if original is not None:
                    originals[index] = original
            originals[daily] = vault.read(daily, optional=True)
            previous = originals[daily]
            if previous is None:
                if prepared is not None:
                    _fail("missing_daily_report")
                state = {"module": MODULE, "version": 1, "date": date, "report_id": uuid.uuid4().hex, "history": []}
                daily_data = ("# Gunluk arsiv hazirligi — " + date + "\n").encode("utf-8")
            else:
                daily_data = previous["data"]
                state = _state(daily_data, date)
            if prepared is not None:
                if state["report_id"] != prepared["report_id"] or state["run_id"] != prepared["run_id"] or state["outcome"] != "prepared":
                    _fail("stale_prepared")
                run_id = prepared["run_id"]
            else:
                run_id = uuid.uuid4().hex
            stamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
            state.update(run_id=run_id, outcome=outcome, updated_at=stamp, snapshot=snapshot)
            state["history"] = (state["history"] + [{"run_id": run_id, "outcome": outcome, "updated_at": stamp, "queue_sets": snapshot["queue"]["sets"], "queue_bytes": snapshot["queue"]["bytes"]}])[-MAX_HISTORY:]
            changes = {daily: _managed(daily_data, _daily_body(state))}
            _state(changes[daily], date)
            reports, evidence = _scan(vault)
            if daily not in evidence:
                reports.append({"relative": daily, "root": "omputer/Raporlar", "date": date, "label": _label(posixpath.basename(daily)[:-3])})
                if len(reports) > MAX_REPORTS:
                    _fail("too_many_reports")
                reports.sort(key=lambda item: (item["date"], item["relative"]), reverse=True)
            for relative, original in originals.items():
                if relative == daily:
                    continue
                selected = reports if relative in ROOT_DOCS else [item for item in reports if item["root"] == posixpath.dirname(relative)]
                changes[relative] = _managed(original["data"], _index_body(relative, selected, daily, state, original["data"]))
            _validate_links(vault, changes, reports, daily)
            _check_reports(vault, evidence)
            # Reject unwritable inputs before publishing even the new daily file.
            for relative, content in changes.items():
                original = originals[relative]
                if original is not None and original["data"] != content and not original["mode"] & stat.S_IWUSR:
                    _fail("readonly_document")
            _commit(vault, changes, originals)
            actual = {}
            for relative, content in changes.items():
                readback = vault.read(relative)["data"]
                if readback != content:
                    _fail("write_verification_failed")
                actual[relative] = readback
            _validate_links(vault, actual, reports, daily)
            _state(actual[daily], date)
            # Report identities not rewritten by us must still match the scan.
            _check_reports(vault, {key: value for key, value in evidence.items() if key != daily})
            return {"version": 1, "report_relative": daily, "report_id": state["report_id"], "run_id": run_id}
        finally:
            vault.close()


def prepare(config, snapshot):
    """Persist pre-transfer evidence and indexes; failure must prevent archiving."""
    try:
        return _operate(config, snapshot)
    except VaultFeedError:
        raise
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        raise VaultFeedError("vault_feed_failed") from None


def finish(config, prepared, snapshot, outcome):
    """Refresh only our identified daily run and indexes with observed outcome."""
    if outcome not in ("prepared", "success", "failed"):
        _fail("invalid_outcome")
    if prepared is None:
        _fail("invalid_prepared")
    try:
        _operate(config, snapshot, prepared, outcome)
    except VaultFeedError:
        raise
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        raise VaultFeedError("vault_feed_failed") from None
