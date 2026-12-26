import fnmatch
import os
import posixpath
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import urllib.parse
from collections import namedtuple

from core import Error

CHUNK = 256 * 1024
SQLITE_MAGIC = b"SQLite format 3\x00"
SIDE_SUFFIXES = ("-wal", "-shm", "-journal")

_Entry = namedtuple("_Entry", "rel kind path st link")


def read_source(cfg, name, out):
    source = _source_config(cfg, name)
    excludes = _excludes(source, name)
    has_path = source.get("path") is not None
    has_cmd = source.get("source_cmd") is not None
    if has_path and has_cmd:
        raise Error(78, f"source {name} has both path and source_cmd",
                    "keep exactly one of path or source_cmd")
    if not has_path and not has_cmd:
        raise Error(78, f"source {name} needs path or source_cmd",
                    "set path or source_cmd for the source")
    if has_cmd:
        _read_source_cmd(source, name, excludes, out)
    else:
        _read_source_path(source, name, excludes, out)
    flush = getattr(out, "flush", None)
    if callable(flush):
        try:
            flush()
        except OSError as exc:
            raise _write_failure(exc) from None


def extract(stream, path, target):
    prefix = _selection_prefix(path)
    target_root = _prepare_target(target)
    matched = False
    dir_meta = []
    sqlite_files = set()
    pending_sidecars = {}
    tracker = _TailTracker(stream)
    for member, tf in _iter_members(tracker):
        name = _archive_name(member.name, 77, "backup archive")
        if member.isdir():
            kind = "dir"
        elif member.isreg():
            kind = "file"
        elif member.issym():
            kind = "symlink"
        else:
            raise Error(77, f"unsafe entry in backup archive: {member.name!r}",
                        "the archive contains a hard link or special file")
        if name == "":
            if kind == "dir":
                continue
            raise Error(77, f"unsafe entry in backup archive: {member.name!r}",
                        "the archive contains an empty path")
        if kind == "symlink" and not _link_inside(name, member.linkname):
            raise Error(77, f"unsafe link in backup archive: {name!r}",
                        "the archive contains a link outside the restore folder")
        if prefix and name != prefix and not name.startswith(prefix + "/"):
            continue
        matched = True
        suffix = _sidecar_suffix(name) if kind != "dir" else None
        base = name[:-len(suffix)] if suffix else None
        if suffix and base in sqlite_files:
            continue
        if kind == "dir":
            _extract_dir(target_root, name, member, dir_meta)
        elif kind == "symlink":
            _extract_symlink(target_root, name, member)
            if suffix:
                pending_sidecars.setdefault(base, []).append(
                    (_dest_path(target_root, name), name))
        else:
            is_sqlite = _extract_file(target_root, name, member, tf)
            if is_sqlite:
                sqlite_files.add(name)
                _drop_pending_sidecars(pending_sidecars, name)
            else:
                pending_sidecars.pop(name, None)
            if suffix and not is_sqlite:
                pending_sidecars.setdefault(base, []).append(
                    (_dest_path(target_root, name), name))
    if prefix and not matched:
        raise Error(1, "the requested path is not in the backup",
                    "check the path inside the snapshot")
    try:
        while tracker.read(CHUNK):
            pass
    except (OSError, EOFError, ValueError):
        raise Error(1, "the backup archive stream failed",
                    "check the snapshot and try again") from None
    if not tracker.complete():
        raise Error(1, "the backup archive is damaged or incomplete",
                    "check the snapshot and try again")
    for dest, mode, mtime, name in sorted(
            dir_meta, key=lambda item: item[0].count(os.sep), reverse=True):
        try:
            os.utime(dest, (mtime, mtime))
            os.chmod(dest, mode)
        except OSError as exc:
            raise Error(1, f"could not set restored folder metadata for {name}",
                        "check permissions in the restore target") from None


def _source_config(cfg, name):
    if not isinstance(cfg, dict) or not isinstance(cfg.get("sources"), dict):
        raise Error(78, "invalid settings: sources is missing",
                    "correct the sources setting")
    if not isinstance(name, str) or name not in cfg["sources"]:
        raise Error(78, f"unknown source {name!r}",
                    "check the source name in the command")
    source = cfg["sources"][name]
    if not isinstance(source, dict):
        raise Error(78, f"source {name} must be a mapping",
                    "correct the source in the config")
    return source


def _excludes(source, name):
    raw = source.get("exclude")
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise Error(78, f"source {name} exclude must be a list",
                    "correct the exclude setting")
    patterns = []
    for item in raw:
        if not isinstance(item, str) or not item or "\x00" in item:
            raise Error(78, f"source {name} has an invalid exclude pattern",
                        "correct the exclude setting")
        pattern = item
        while pattern.startswith("./"):
            pattern = pattern[2:]
        pattern = pattern.rstrip("/")
        parts = pattern.split("/") if pattern else []
        if (not pattern or pattern.startswith("/")
                or any(part in ("", ".", "..") for part in parts)):
            raise Error(78, f"source {name} has an invalid exclude pattern",
                        "correct the exclude setting")
        patterns.append(pattern)
    return patterns


def _excluded(rel, patterns):
    if not patterns:
        return False
    parts = rel.split("/")
    for pattern in patterns:
        if "/" in pattern:
            if fnmatch.fnmatchcase(rel, pattern):
                return True
        elif any(fnmatch.fnmatchcase(part, pattern) for part in parts):
            return True
    return False


def _sidecar_suffix(name):
    base = posixpath.basename(name)
    for suffix in SIDE_SUFFIXES:
        if len(base) > len(suffix) and base.endswith(suffix):
            return suffix
    return None


def _archive_name(raw, code, what):
    if not isinstance(raw, str) or "\x00" in raw:
        raise Error(code, f"unsafe path in {what}", "fix the archive")
    if raw.startswith("/"):
        raise Error(code, f"absolute path in {what}: {raw[:200]!r}",
                    "fix the archive")
    name = raw
    while name.startswith("./"):
        name = name[2:]
    if name in ("", "."):
        return ""
    if name.endswith("/"):
        name = name[:-1]
    if not name or name.startswith("/"):
        raise Error(code, f"unsafe path in {what}: {raw[:200]!r}",
                    "fix the archive")
    if any(part in ("", ".", "..") for part in name.split("/")):
        raise Error(code, f"unsafe path in {what}: {raw[:200]!r}",
                    "fix the archive")
    return name


def _link_inside(name, link):
    if not isinstance(link, str) or not link or "\x00" in link:
        return False
    if link.startswith("/"):
        return False
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(name), link))
    if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
        return False
    return True


def _selection_prefix(path):
    if path is None:
        return ""
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str) or "\x00" in path:
        raise Error(2, "restore path must be a relative path inside the backup",
                    "use '.' or a path such as 'dir/file'")
    if path in ("", ".", "/"):
        return ""
    prefix = path
    while prefix.startswith("./"):
        prefix = prefix[2:]
    if prefix.endswith("/"):
        prefix = prefix[:-1]
    if not prefix or prefix.startswith("/"):
        raise Error(2, "restore path must be a relative path inside the backup",
                    "use '.' or a path such as 'dir/file'")
    if any(part in ("", ".", "..") for part in prefix.split("/")):
        raise Error(2, "restore path must stay inside the backup",
                    "use a relative path without '..'")
    return prefix


def _prepare_target(target):
    if isinstance(target, os.PathLike):
        target = os.fspath(target)
    if not isinstance(target, str) or not target or "\x00" in target:
        raise Error(2, "restore target must be a folder path",
                    "choose an empty folder")
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        try:
            os.makedirs(target, mode=0o700, exist_ok=True)
            st = os.lstat(target)
        except OSError:
            raise Error(2, "could not create the restore target",
                        "choose an empty folder that can be created") from None
    except OSError:
        raise Error(2, "restore target cannot be read",
                    "choose an empty folder") from None
    if stat.S_ISLNK(st.st_mode):
        raise Error(2, "restore target is a symlink",
                    "choose an empty folder")
    if not stat.S_ISDIR(st.st_mode):
        raise Error(2, "restore target is not a folder",
                    "choose an empty folder")
    try:
        if os.listdir(target):
            raise Error(2, "restore target is not empty",
                        "choose an empty folder")
    except OSError:
        raise Error(2, "restore target cannot be read",
                    "choose an empty folder") from None
    return os.path.realpath(target)


def _iter_members(stream):
    try:
        tf = tarfile.open(fileobj=stream, mode="r|")
    except (tarfile.TarError, OSError, EOFError, ValueError):
        raise Error(1, "the backup stream is not a valid tar archive",
                    "check the snapshot and try again") from None
    try:
        while True:
            try:
                member = tf.next()
            except (tarfile.TarError, OSError, EOFError, ValueError):
                raise Error(1, "the backup archive is damaged or incomplete",
                            "check the snapshot and try again") from None
            if member is None:
                break
            yield member, tf
    finally:
        try:
            tf.close()
        except Exception:
            pass


def _dest_path(target_root, name):
    return os.path.join(target_root, *name.split("/"))


def _drop_pending_sidecars(pending, base):
    items = pending.pop(base, None)
    if not items:
        return
    for dest, name in items:
        try:
            os.unlink(dest)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise Error(1, f"could not remove stale sidecar {name}: "
                           f"{exc.strerror or 'error'}",
                        "check permissions in the restore target") from None


def _ensure_parent(target_root, name):
    current = target_root
    for part in name.split("/")[:-1]:
        current = os.path.join(current, part)
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            try:
                os.mkdir(current, 0o700)
            except OSError as exc:
                raise Error(1, f"could not create a folder for {name}: "
                               f"{exc.strerror or 'error'}",
                            "check permissions in the restore target") from None
            continue
        except OSError as exc:
            raise Error(1, f"could not read the restore target for {name}: "
                           f"{exc.strerror or 'error'}",
                        "check permissions in the restore target") from None
        if stat.S_ISLNK(st.st_mode):
            real = os.path.realpath(current)
            if real != target_root and not real.startswith(target_root + os.sep):
                raise Error(77, f"unsafe link in backup archive: {name!r}",
                            "the archive contains a link outside the restore folder")
            if not os.path.isdir(real):
                raise Error(77, f"archive path conflicts with an existing entry: {name!r}",
                            "the archive is unsafe or has duplicate entries")
        elif not stat.S_ISDIR(st.st_mode):
            raise Error(77, f"archive path conflicts with an existing entry: {name!r}",
                        "the archive is unsafe or has duplicate entries")


def _extract_dir(target_root, name, member, dir_meta):
    _ensure_parent(target_root, name)
    dest = _dest_path(target_root, name)
    try:
        st = os.lstat(dest)
    except FileNotFoundError:
        try:
            os.mkdir(dest, 0o700)
            st = os.lstat(dest)
        except OSError as exc:
            raise Error(1, f"could not create folder {name}: "
                           f"{exc.strerror or 'error'}",
                        "check free space and permissions in the restore target") from None
    except OSError as exc:
        raise Error(1, f"could not read the restore target for {name}: "
                       f"{exc.strerror or 'error'}",
                    "check permissions in the restore target") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise Error(77, f"archive path conflicts with an existing entry: {name!r}",
                    "the archive is unsafe or has duplicate entries")
    dir_meta.append((dest, stat.S_IMODE(member.mode) & 0o777,
                     max(0, int(member.mtime)), name))


def _extract_symlink(target_root, name, member):
    _ensure_parent(target_root, name)
    dest = _dest_path(target_root, name)
    try:
        os.lstat(dest)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise Error(1, f"could not read the restore target for {name}: "
                       f"{exc.strerror or 'error'}",
                    "check permissions in the restore target") from None
    else:
        raise Error(77, f"archive path conflicts with an existing entry: {name!r}",
                    "the archive is unsafe or has duplicate entries")
    try:
        os.symlink(member.linkname, dest)
    except OSError as exc:
        raise Error(1, f"could not restore link {name}: {exc.strerror or 'error'}",
                    "check permissions in the restore target") from None


def _extract_file(target_root, name, member, tf):
    _ensure_parent(target_root, name)
    dest = _dest_path(target_root, name)
    try:
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        raise Error(77, f"archive path conflicts with an existing entry: {name!r}",
                    "the archive is unsafe or has duplicate entries") from None
    except OSError as exc:
        raise Error(1, f"could not restore file {name}: {exc.strerror or 'error'}",
                    "check free space and permissions in the restore target") from None
    try:
        src = tf.extractfile(member)
        if src is None:
            raise Error(1, "the backup archive is damaged or incomplete",
                        "check the snapshot and try again")
        remaining = member.size
        head = b""
        while remaining > 0:
            try:
                chunk = src.read(min(CHUNK, remaining))
            except (tarfile.TarError, OSError, EOFError, ValueError):
                raise Error(1, "the backup archive is damaged or incomplete",
                            "check the snapshot and try again") from None
            if not chunk:
                raise Error(1, "the backup archive is damaged or incomplete",
                            "check the snapshot and try again")
            if len(head) < len(SQLITE_MAGIC):
                head += chunk[:len(SQLITE_MAGIC) - len(head)]
            view = memoryview(chunk)
            while view:
                try:
                    written = os.write(fd, view)
                except OSError as exc:
                    raise Error(1, f"could not restore file {name}: "
                                   f"{exc.strerror or 'error'}",
                                "check free space and permissions in the restore target") from None
                if written <= 0:
                    raise Error(1, f"could not restore file {name}",
                                "check free space and permissions in the restore target")
                view = view[written:]
            remaining -= len(chunk)
        mtime = max(0, int(member.mtime))
        mode = stat.S_IMODE(member.mode) & 0o777
        try:
            os.utime(fd, (mtime, mtime))
            os.fchmod(fd, mode)
        except OSError as exc:
            raise Error(1, f"could not set restored file metadata for {name}: "
                           f"{exc.strerror or 'error'}",
                        "check permissions in the restore target") from None
        return head == SQLITE_MAGIC
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _read_source_path(source, name, excludes, out):
    raw_path = source.get("path")
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        raise Error(78, f"source {name} path must be a non-empty string",
                    "correct the path setting")
    if not os.path.isabs(raw_path):
        raise Error(78, f"source {name} path must be absolute",
                    "correct the path setting")
    root_path = os.path.abspath(raw_path)
    try:
        root_st = os.stat(root_path)
    except OSError as exc:
        raise Error(1, f"source {name} cannot be read: "
                       f"{exc.strerror or 'error'}",
                    "check the source path in the config") from None
    if stat.S_ISDIR(root_st.st_mode):
        root_dir = root_path
        single = None
    elif stat.S_ISREG(root_st.st_mode):
        root_dir = os.path.dirname(root_path)
        real_path = os.path.realpath(root_path)
        st = os.stat(real_path)
        single = _Entry(os.path.basename(root_path), "file", real_path, st, None)
    else:
        raise Error(1, f"source {name} is not a folder or file",
                    "check the source path in the config")
    sqlite_raw = source.get("sqlite")
    if sqlite_raw is None:
        sqlite_raw = []
    if not isinstance(sqlite_raw, (list, tuple)):
        raise Error(78, f"source {name} sqlite must be a list",
                    "correct the sqlite setting")
    entries = []
    if single is not None:
        entries.append(single)
    else:
        stack = [("", root_path)]
        while stack:
            rel_dir, dir_path = stack.pop()
            try:
                with os.scandir(dir_path) as scan:
                    children = sorted(scan, key=lambda item: item.name)
            except OSError as exc:
                shown = rel_dir or "."
                raise Error(1, f"source {name} cannot read {shown}: "
                               f"{exc.strerror or 'error'}",
                            "check permissions in the source folder") from None
            for child in children:
                rel = f"{rel_dir}/{child.name}" if rel_dir else child.name
                if _excluded(rel, excludes):
                    continue
                try:
                    st = child.stat(follow_symlinks=False)
                except OSError as exc:
                    raise Error(1, f"source {name} cannot read {rel}: "
                                   f"{exc.strerror or 'error'}",
                                "check permissions in the source folder") from None
                if stat.S_ISDIR(st.st_mode):
                    entries.append(_Entry(rel, "dir", child.path, st, None))
                    stack.append((rel, child.path))
                elif stat.S_ISREG(st.st_mode):
                    entries.append(_Entry(rel, "file", child.path, st, None))
                elif stat.S_ISLNK(st.st_mode):
                    try:
                        link = os.readlink(child.path)
                    except OSError as exc:
                        raise Error(1, f"source {name} cannot read link {rel}: "
                                       f"{exc.strerror or 'error'}",
                                    "check permissions in the source folder") from None
                    if _link_inside(rel, link):
                        entries.append(_Entry(rel, "symlink", child.path, st, link))
    entries.sort(key=lambda entry: entry.rel)
    rel_entries = {entry.rel: entry for entry in entries}
    db_rels = set()
    for raw in sqlite_raw:
        rel = _sqlite_rel(raw, root_dir, name)
        if _excluded(rel, excludes):
            continue
        entry = rel_entries.get(rel)
        if entry is None:
            raise Error(1, f"sqlite path {rel} is missing",
                        "add the database or remove it from the sqlite setting")
        if entry.kind != "file":
            raise Error(1, f"sqlite path {rel} is not a regular file",
                        "check the sqlite setting")
        db_rels.add(rel)
    for entry in entries:
        if (entry.kind == "file" and entry.rel.endswith(".db")
                and entry.rel not in db_rels):
            if _is_sqlite_file(entry.path, entry.rel, name):
                db_rels.add(entry.rel)
    sidecar_rels = set()
    for rel in db_rels:
        for suffix in SIDE_SUFFIXES:
            sidecar_rels.add(rel + suffix)
    if sidecar_rels:
        entries = [entry for entry in entries if entry.rel not in sidecar_rels]
    _write_path_tar(entries, db_rels, name, out)


def _sqlite_rel(raw, root_dir, name):
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise Error(78, f"source {name} sqlite must be a list of paths",
                    "correct the sqlite setting")
    if os.path.isabs(raw):
        rel = os.path.relpath(raw, root_dir)
        rel = rel.replace(os.sep, "/")
    else:
        rel = raw
        while rel.startswith("./"):
            rel = rel[2:]
    if (not rel or rel in (".", "..") or rel.startswith("../")
            or rel.startswith("/")):
        raise Error(78, f"source {name} has a sqlite path outside its path",
                    "correct the sqlite setting")
    if any(part in ("", ".", "..") for part in rel.split("/")):
        raise Error(78, f"source {name} has an invalid sqlite path",
                    "correct the sqlite setting")
    return rel


def _is_sqlite_file(path, rel, source_name):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise Error(1, f"source {source_name} cannot read {rel}: "
                       f"{exc.strerror or 'error'}",
                    "check permissions in the source folder") from None
    try:
        with os.fdopen(fd, "rb") as stream:
            try:
                head = stream.read(len(SQLITE_MAGIC))
            except OSError as exc:
                raise Error(1, f"source {source_name} cannot read {rel}: "
                               f"{exc.strerror or 'error'}",
                            "check permissions in the source folder") from None
    except OSError as exc:
        raise Error(1, f"source {source_name} cannot read {rel}: "
                       f"{exc.strerror or 'error'}",
                    "check permissions in the source folder") from None
    return head == SQLITE_MAGIC


def _write_path_tar(entries, db_rels, name, out):
    with tempfile.TemporaryDirectory(prefix="backup-collect-") as tmp:
        try:
            tf = tarfile.open(fileobj=out, mode="w|")
        except OSError as exc:
            raise _write_failure(exc) from None
        counter = 0
        for entry in entries:
            if entry.rel in db_rels:
                copy_path = os.path.join(tmp, f"db{counter}.sqlite")
                counter += 1
                _sqlite_copy(entry.path, copy_path, entry.rel)
                try:
                    st = os.stat(copy_path)
                except OSError as exc:
                    raise Error(1, f"could not read the database copy for {entry.rel}: "
                                   f"{exc.strerror or 'error'}",
                                "check free space and try again") from None
                info = _tar_info(entry.rel, "file", entry.st.st_mode,
                                 entry.st.st_mtime, st.st_size)
                try:
                    with open(copy_path, "rb") as stream:
                        tf.addfile(info, stream)
                except OSError as exc:
                    raise Error(1, f"could not add {entry.rel} to the tar stream: "
                                   f"{exc.strerror or 'error'}",
                                "check free space and the output path") from None
            elif entry.kind == "dir":
                info = _tar_info(entry.rel, "dir", entry.st.st_mode,
                                 entry.st.st_mtime)
                try:
                    tf.addfile(info)
                except OSError as exc:
                    raise Error(1, f"could not write the tar stream: "
                                   f"{exc.strerror or 'error'}",
                                "check free space and the output path") from None
            elif entry.kind == "symlink":
                info = _tar_info(entry.rel, "symlink", entry.st.st_mode,
                                 entry.st.st_mtime, link=entry.link)
                try:
                    tf.addfile(info)
                except OSError as exc:
                    raise Error(1, f"could not write the tar stream: "
                                   f"{exc.strerror or 'error'}",
                                "check free space and the output path") from None
            else:
                _add_file(tf, entry)
        try:
            tf.close()
        except OSError as exc:
            raise Error(1, f"could not write the tar stream: "
                           f"{exc.strerror or 'error'}",
                        "check free space and the output path") from None


def _tar_info(rel, kind, mode, mtime, size=0, link=None):
    info = tarfile.TarInfo(rel)
    info.mode = stat.S_IMODE(mode) & 0o777
    info.mtime = max(0, int(mtime))
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.size = 0
    if kind == "dir":
        info.type = tarfile.DIRTYPE
    elif kind == "symlink":
        info.type = tarfile.SYMTYPE
        info.linkname = link
    else:
        info.type = tarfile.REGTYPE
        info.size = size
    return info


def _add_file(tf, entry):
    try:
        fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise Error(1, f"source file cannot be read: {entry.rel}: "
                       f"{exc.strerror or 'error'}",
                    "check permissions in the source folder") from None
    try:
        try:
            st = os.fstat(fd)
        except OSError as exc:
            raise Error(1, f"source file cannot be read: {entry.rel}: "
                           f"{exc.strerror or 'error'}",
                        "check permissions in the source folder") from None
        if not stat.S_ISREG(st.st_mode):
            raise Error(1, f"source file changed while reading: {entry.rel}",
                        "run the backup again")
        info = _tar_info(entry.rel, "file", st.st_mode, st.st_mtime, st.st_size)
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            try:
                tf.addfile(info, stream)
            except OSError as exc:
                raise Error(1, f"could not add {entry.rel} to the tar stream: "
                               f"{exc.strerror or 'error'}",
                            "check permissions in the source folder and free space") from None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _sqlite_copy(src_path, dest_path, rel):
    uri = "file:" + urllib.parse.quote(os.path.abspath(src_path), safe="/")
    source = None
    last = None
    for mode in ("rw", "ro"):
        candidate = None
        try:
            candidate = sqlite3.connect(uri + f"?mode={mode}", uri=True, timeout=5.0)
            candidate.execute("SELECT count(*) FROM sqlite_master").fetchone()
            source = candidate
            break
        except sqlite3.Error as exc:
            last = exc
            if candidate is not None:
                try:
                    candidate.close()
                except sqlite3.Error:
                    pass
    if source is None:
        raise Error(1, f"could not open the database {rel}: {last or 'error'}",
                    "check the database is readable and not corrupt")
    try:
        try:
            target = sqlite3.connect(dest_path)
            try:
                source.backup(target)
            finally:
                target.close()
        except sqlite3.Error as exc:
            raise Error(1, f"could not copy the database {rel}: {exc}",
                        "close the program using the database or check the file") from None
    finally:
        source.close()


def _read_source_cmd(source, name, excludes, out):
    cmd = source.get("source_cmd")
    if (not isinstance(cmd, (list, tuple)) or not cmd
            or not all(isinstance(item, str) for item in cmd) or not cmd[0]):
        raise Error(78, f"source {name} source_cmd must be a non-empty list of strings",
                    "correct source_cmd in the config")
    sqlite_raw = source.get("sqlite")
    if sqlite_raw is not None:
        if not isinstance(sqlite_raw, (list, tuple)):
            raise Error(78, f"source {name} sqlite must be a list",
                        "correct the sqlite setting")
        if sqlite_raw:
            raise Error(78, f"source {name} cannot combine source_cmd with sqlite",
                        "let the source command produce clean copies or use path")
    try:
        err = tempfile.TemporaryFile()
    except OSError as exc:
        raise Error(1, f"source command for {name} could not start: "
                       f"{exc.strerror or 'no temporary file'}",
                    "check free space") from None
    try:
        try:
            proc = subprocess.Popen(list(cmd), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=err)
        except OSError as exc:
            raise Error(1, f"source command for {name} could not start: "
                           f"{exc.strerror or exc.__class__.__name__}",
                        "check source_cmd and that the program can run") from None
        try:
            _copy_external_tar(proc.stdout, out, name, excludes)
        except BaseException as exc:
            rc = proc.poll()
            killed = False
            if rc is None:
                try:
                    rc = proc.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    killed = True
                    rc = proc.wait()
            else:
                proc.wait()
            try:
                proc.stdout.close()
            except OSError:
                pass
            if (not killed and rc != 0 and isinstance(exc, Error)
                    and exc.code == 1):
                raise Error(1, f"source command for {name} failed with exit status "
                               f"{_exit_status(rc)}",
                            "check the source command and its log") from exc
            raise
        try:
            while proc.stdout.read(CHUNK):
                pass
        except (OSError, ValueError):
            pass
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
        rc = proc.wait()
        if rc != 0:
            raise Error(1, f"source command for {name} exited with status "
                           f"{_exit_status(rc)}",
                        "check the source command and its log")
    finally:
        err.close()


def _exit_status(rc):
    return f"signal {-rc}" if rc < 0 else str(rc)


def _copy_external_tar(stream, out, source_name, excludes):
    tracker = _TailTracker(stream)
    try:
        tf = tarfile.open(fileobj=tracker, mode="r|")
    except (tarfile.TarError, OSError, EOFError, ValueError):
        raise Error(1, f"source command for {source_name} did not produce a valid tar stream",
                    "fix the source command") from None
    try:
        try:
            tf_out = tarfile.open(fileobj=out, mode="w|")
        except OSError as exc:
            raise _write_failure(exc) from None
        explicit_paths = set()
        directory_paths = set()
        other_paths = set()
        sqlite_paths = set()
        while True:
            try:
                member = tf.next()
            except (tarfile.TarError, OSError, EOFError, ValueError):
                raise Error(1, f"source command for {source_name} produced a damaged tar stream",
                            "fix the source command") from None
            if member is None:
                break
            name = _archive_name(member.name, 1,
                                 f"source command output for {source_name}")
            if member.isdir():
                kind = "dir"
            elif member.isreg():
                kind = "file"
            elif member.issym():
                kind = "symlink"
            else:
                raise Error(1, f"source command for {source_name} produced an "
                               f"unsupported entry: {name or member.name!r}",
                            "fix the source command")
            if name == "":
                if kind == "dir":
                    continue
                raise Error(1, f"source command for {source_name} produced a bad path",
                            "fix the source command")
            _register_archive_path(name, kind, explicit_paths, directory_paths,
                                   other_paths, source_name)
            if kind == "symlink" and not _link_inside(name, member.linkname):
                raise Error(1, f"source command for {source_name} produced an unsafe "
                               f"link: {name!r}",
                            "fix the source command")
            if _excluded(name, excludes):
                continue
            suffix = _sidecar_suffix(name) if kind != "dir" else None
            if suffix and name[:-len(suffix)] in sqlite_paths:
                continue
            info = _validated_info(name, kind, member)
            try:
                if kind == "file":
                    src = tf.extractfile(member)
                    if src is None:
                        raise Error(1, f"source command for {source_name} produced a "
                                       f"damaged tar stream",
                                    "fix the source command")
                    head = _read_head(src, member.size, source_name)
                    if head == SQLITE_MAGIC:
                        sqlite_paths.add(name)
                    reader = _BoundedReader(src, member.size, source_name, head)
                    tf_out.addfile(info, reader)
                else:
                    tf_out.addfile(info)
            except Error:
                raise
            except OSError as exc:
                raise Error(1, f"could not write the tar stream: "
                               f"{exc.strerror or exc.__class__.__name__}",
                            "check free space and the output path") from None
        try:
            while tracker.read(CHUNK):
                pass
        except (OSError, EOFError, ValueError):
            raise Error(1, f"source command for {source_name} produced a damaged tar stream",
                        "fix the source command") from None
        if not tracker.complete():
            raise Error(1, f"source command for {source_name} produced a damaged or incomplete tar stream",
                        "fix the source command")
        try:
            tf_out.close()
        except OSError as exc:
            raise _write_failure(exc) from None
    finally:
        try:
            tf.close()
        except Exception:
            pass


class _TailTracker:
    def __init__(self, stream):
        self.stream = stream
        self.zeros = 0
        self.limit = 1024

    def read(self, size=-1):
        data = self.stream.read(size)
        if not data:
            return data
        if data[-1] != 0:
            self.zeros = 0
            return data
        index = len(data) - 1
        count = 0
        while index >= 0 and data[index] == 0 and count < self.limit:
            index -= 1
            count += 1
        if count >= self.limit:
            self.zeros = self.limit
        elif index >= 0:
            self.zeros = count
        else:
            self.zeros = min(self.limit, self.zeros + count)
        return data

    def complete(self):
        return self.zeros >= self.limit


def _register_archive_path(name, kind, explicit, directories, others, source_name):
    if name in explicit:
        raise Error(1, f"source command for {source_name} produced duplicate path: "
                       f"{name!r}",
                    "fix the source command")
    parts = name.split("/")
    for index in range(1, len(parts)):
        if "/".join(parts[:index]) in others:
            raise Error(1, f"source command for {source_name} has an ancestor type "
                           f"conflict: {name!r}",
                        "fix the source command")
    if kind != "dir" and name in directories:
        raise Error(1, f"source command for {source_name} has an ancestor type "
                       f"conflict: {name!r}",
                    "fix the source command")
    explicit.add(name)
    if kind == "dir":
        directories.add(name)
    else:
        others.add(name)
    for index in range(1, len(parts)):
        directories.add("/".join(parts[:index]))


def _read_head(source, size, source_name):
    want = min(len(SQLITE_MAGIC), size)
    head = b""
    while len(head) < want:
        try:
            chunk = source.read(want - len(head))
        except (tarfile.TarError, OSError, EOFError, ValueError):
            raise Error(1, f"source command for {source_name} produced a "
                           f"damaged tar stream",
                        "fix the source command") from None
        if not chunk:
            raise Error(1, f"source command for {source_name} produced a "
                           f"damaged tar stream",
                        "fix the source command")
        head += chunk
    return head


class _BoundedReader:
    def __init__(self, source, size, source_name, prefix=b""):
        self.source = source
        self.prefix = prefix
        self.remaining = size - len(prefix)
        self.source_name = source_name

    def read(self, size=-1):
        if size is None or size < 0:
            limit = CHUNK
        else:
            limit = size
        if limit <= 0:
            return b""
        taken = self.prefix[:limit]
        self.prefix = self.prefix[len(taken):]
        ask = min(limit - len(taken), self.remaining)
        if not ask:
            return taken
        try:
            data = self.source.read(ask)
        except (tarfile.TarError, OSError, EOFError, ValueError):
            raise Error(1, f"source command for {self.source_name} produced a "
                           f"damaged tar stream",
                        "fix the source command") from None
        if not data:
            raise Error(1, f"source command for {self.source_name} produced a "
                           f"damaged tar stream",
                        "fix the source command") from None
        self.remaining -= len(data)
        return taken + data


def _validated_info(name, kind, member):
    info = tarfile.TarInfo(name)
    mode = member.mode if isinstance(member.mode, int) else 0o644
    info.mode = mode & 0o777
    mtime = member.mtime if isinstance(member.mtime, (int, float)) else 0
    info.mtime = max(0, int(mtime))
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.size = 0
    if kind == "dir":
        info.type = tarfile.DIRTYPE
    elif kind == "symlink":
        info.type = tarfile.SYMTYPE
        info.linkname = member.linkname
    else:
        info.type = tarfile.REGTYPE
        info.size = member.size
    return info


def _write_failure(exc):
    reason = getattr(exc, "strerror", None) or exc.__class__.__name__
    return Error(1, f"could not write the tar stream: {reason}",
                 "check free space and the output path")
