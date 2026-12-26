import base64
import io
import json
import os
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from collect import extract, read_source
from core import Error

ROOT = Path(__file__).resolve().parent.parent
SPEC = json.loads((ROOT / "spec" / "collect.json").read_text())
READ_SPEC = SPEC["read"]
EXTRACT_SPEC = SPEC["extract"]

CMD_TAR = (
    "import base64, io, json, sys, tarfile\n"
    "items = json.loads(sys.argv[1])\n"
    "exit_code = int(sys.argv[2]) if len(sys.argv) > 2 else 0\n"
    "out = tarfile.open(fileobj=sys.stdout.buffer, mode='w|')\n"
    "for item in items:\n"
    "    info = tarfile.TarInfo(item['name'])\n"
    "    if 'symlink' in item:\n"
    "        info.type = tarfile.SYMTYPE\n"
    "        info.linkname = item['symlink']\n"
    "        info.mode = 0o777\n"
    "        out.addfile(info)\n"
    "        continue\n"
    "    if 'hardlink' in item:\n"
    "        info.type = tarfile.LNKTYPE\n"
    "        info.linkname = item['hardlink']\n"
    "        info.mode = 0o644\n"
    "        out.addfile(info)\n"
    "        continue\n"
    "    if item.get('dir'):\n"
    "        info.type = tarfile.DIRTYPE\n"
    "        info.mode = 0o755\n"
    "        out.addfile(info)\n"
    "        continue\n"
    "    data = base64.b64decode(item['data'])\n"
    "    info.type = tarfile.REGTYPE\n"
    "    info.size = len(data)\n"
    "    info.mode = item.get('mode', 0o644)\n"
    "    info.uid = item.get('uid', 0)\n"
    "    info.gid = item.get('gid', 0)\n"
    "    out.addfile(info, io.BytesIO(data))\n"
    "out.close()\n"
    "if exit_code:\n"
    "    sys.exit(exit_code)\n"
)


def _cmd_item(name, data=b"", mode=0o644, symlink=None, hardlink=None, uid=0, gid=0):
    item = {"name": name, "mode": mode, "uid": uid, "gid": gid,
            "data": base64.b64encode(data).decode()}
    if symlink is not None:
        item["symlink"] = symlink
    if hardlink is not None:
        item["hardlink"] = hardlink
    return item


def _cmd_dir(name):
    return {"name": name, "dir": True}


def _sqlite_bytes(rows):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "db.sqlite"
        conn = _make_db(path, rows)
        conn.close()
        return path.read_bytes()


def _tar_command(items, exit_code=None):
    argv = [sys.executable, "-c", CMD_TAR, json.dumps(items)]
    if exit_code is not None:
        argv.append(str(exit_code))
    return argv


def _tar_bytes(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for item in entries:
            kind = item.get("kind", "file")
            info = tarfile.TarInfo(item["name"])
            info.mode = item.get("mode", 0o644)
            info.mtime = item.get("mtime", 1700000000)
            info.uid = item.get("uid", 0)
            info.gid = item.get("gid", 0)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                info.size = 0
                tf.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = item["target"]
                info.size = 0
                tf.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = item["target"]
                info.size = 0
                tf.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                info.size = 0
                tf.addfile(info)
            else:
                data = item.get("data", b"")
                info.type = tarfile.REGTYPE
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _tar_snapshot(blob):
    members = {}
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:") as tf:
        for member in tf.getmembers():
            if member.isfile():
                value = tf.extractfile(member).read()
            elif member.issym():
                value = ("symlink", member.linkname)
            else:
                value = ("dir",)
            members[member.name] = (member, value)
    return members


def _make_db(path, rows, wal=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE items (value TEXT)")
    conn.executemany("INSERT INTO items VALUES (?)", [(row,) for row in rows])
    conn.commit()
    return conn


def _db_values(blob):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "copy.db"
        path.write_bytes(blob)
        conn = sqlite3.connect(path)
        try:
            return [row[0] for row in conn.execute("SELECT value FROM items ORDER BY value")]
        finally:
            conn.close()


class _CountingStream(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.saw_eof = False

    def read(self, size=-1):
        data = super().read(size)
        if data == b"":
            self.saw_eof = True
        return data


class CollectReadTests(unittest.TestCase):
    def test_path_collects_clean_sqlite_and_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            root.mkdir()
            for rel in READ_SPEC["kept_files"]:
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(("body:" + rel).encode())
            for rel in READ_SPEC["excluded_files"]:
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"excluded")
            safe = READ_SPEC["safe_link"]
            os.symlink(safe["target"], root / safe["name"])
            for link in READ_SPEC["unsafe_links"]:
                os.symlink(link["target"], root / link["name"])
            dbs = READ_SPEC["sqlite_db"]
            live = _make_db(root / dbs["path"], dbs["rows"], wal=True)
            auto = READ_SPEC["auto_sqlite"]
            auto_conn = _make_db(root / auto["path"], auto["rows"])
            auto_conn.close()
            for rel in READ_SPEC["sidecars"]:
                path = root / rel
                if not path.exists():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"stale-sidecar")
            cfg = {"sources": {"home": {
                "name": "home",
                "path": str(root),
                "sqlite": READ_SPEC["explicit_sqlite"],
                "exclude": READ_SPEC["exclude"],
            }}}
            out = io.BytesIO()
            try:
                read_source(cfg, "home", out)
            finally:
                live.close()
            members = _tar_snapshot(out.getvalue())
            names = set(members)
            for rel in READ_SPEC["kept_files"]:
                self.assertIn(rel, names)
                member, value = members[rel]
                self.assertEqual(value, ("body:" + rel).encode())
                self.assertEqual((member.uid, member.gid), (0, 0))
            for rel in READ_SPEC["excluded_files"]:
                self.assertNotIn(rel, names)
            for link in READ_SPEC["unsafe_links"]:
                self.assertNotIn(link["name"], names)
            self.assertIn(safe["name"], names)
            self.assertEqual(members[safe["name"]][1], ("symlink", safe["target"]))
            for name in READ_SPEC["sidecars"]:
                self.assertNotIn(name, names)
            self.assertIn(dbs["path"], names)
            self.assertEqual(_db_values(members[dbs["path"]][1]),
                             sorted(dbs["rows"]))
            self.assertIn(auto["path"], names)
            self.assertEqual(_db_values(members[auto["path"]][1]),
                             sorted(auto["rows"]))
            target = Path(tmp) / "restored"
            extract(io.BytesIO(out.getvalue()), ".", target)
            for rel in READ_SPEC["kept_files"]:
                self.assertEqual((target / rel).read_bytes(),
                                 ("body:" + rel).encode())
            for rel in READ_SPEC["excluded_files"]:
                self.assertFalse((target / rel).exists())
            self.assertFalse((target / READ_SPEC["unsafe_links"][0]["name"]).is_symlink())
            self.assertTrue((target / safe["name"]).is_symlink())

    def test_absolute_sqlite_path_is_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            root.mkdir()
            db_path = root / "state.sqlite3"
            conn = _make_db(db_path, ["only"])
            conn.close()
            cfg = {"sources": {"db": {
                "name": "db",
                "path": str(root),
                "sqlite": [str(db_path)],
            }}}
            out = io.BytesIO()
            read_source(cfg, "db", out)
            members = _tar_snapshot(out.getvalue())
            self.assertIn("state.sqlite3", members)
            self.assertEqual(_db_values(members["state.sqlite3"][1]), ["only"])

    def test_missing_explicit_sqlite_fails_unless_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            root.mkdir()
            (root / "present.txt").write_bytes(b"present")
            cfg = {"sources": {"db": {
                "name": "db",
                "path": str(root),
                "sqlite": ["gone.db"],
            }}}
            with self.assertRaises(Error) as caught:
                read_source(cfg, "db", io.BytesIO())
            self.assertEqual(caught.exception.code, 1)
            self.assertIn("gone.db", caught.exception.detail)
            cfg["sources"]["db"]["exclude"] = ["gone.db"]
            out = io.BytesIO()
            read_source(cfg, "db", out)
            self.assertIn("present.txt", _tar_snapshot(out.getvalue()))

    def test_invalid_sqlite_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            root.mkdir()
            (root / "broken.sqlite3").write_bytes(b"not a database")
            cfg = {"sources": {"db": {
                "name": "db",
                "path": str(root),
                "sqlite": ["broken.sqlite3"],
            }}}
            with self.assertRaises(Error) as caught:
                read_source(cfg, "db", io.BytesIO())
            self.assertEqual(caught.exception.code, 1)
            self.assertIn("broken.sqlite3", caught.exception.detail)

    def test_bad_source_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            root.mkdir()
            cases = [
                {"sources": {}},
                {"sources": {"bad": {"name": "bad", "path": "relative"}}},
                {"sources": {"bad": {"name": "bad"}}},
                {"sources": {"bad": {"name": "bad", "path": str(root),
                                     "source_cmd": [sys.executable, "-c", "pass"]}}},
                {"sources": {"bad": {"name": "bad", "path": str(root),
                                     "exclude": ["../escape"]}}},
                {"sources": {"bad": {"name": "bad", "source_cmd": ["echo"],
                                     "sqlite": ["x.db"]}}},
                {"sources": {"bad": {"name": "bad", "source_cmd": []}}},
                {"sources": {"bad": {"name": "bad", "path": str(root),
                                     "sqlite": [str(Path(tmp) / "other.db")]}}},
            ]
            for cfg in cases:
                name = next(iter(cfg["sources"]), "missing")
                with self.assertRaises(Error) as caught:
                    read_source(cfg, name, io.BytesIO())
                self.assertEqual(caught.exception.code, 78, cfg)
            with self.assertRaises(Error) as caught:
                read_source({"sources": {}}, "missing", io.BytesIO())
            self.assertEqual(caught.exception.code, 78)
            missing = {"sources": {"gone": {
                "name": "gone", "path": str(Path(tmp) / "missing")}}}
            with self.assertRaises(Error) as caught:
                read_source(missing, "gone", io.BytesIO())
            self.assertEqual(caught.exception.code, 1)

    def test_source_cmd_validates_and_normalizes_tar(self):
        spec = READ_SPEC["source_cmd"]
        items = [_cmd_dir("docs"), _cmd_dir("state")]
        items += [_cmd_item(name, body.encode(), mode=0o640, uid=123, gid=456)
                  for name, body in spec["files"].items()]
        db_spec = spec["sqlite"]
        db_bytes = _sqlite_bytes(db_spec["rows"])
        items.append(_cmd_item(db_spec["name"], db_bytes))
        items.append(_cmd_item(db_spec["sidecar"], b"stale"))
        link = spec["link"]
        items.append(_cmd_item(link["name"], symlink=link["target"]))
        cfg = {"sources": {"agent": {
            "name": "agent",
            "source_cmd": _tar_command(items),
            "exclude": spec["exclude"],
        }}}
        out = io.BytesIO()
        read_source(cfg, "agent", out)
        members = _tar_snapshot(out.getvalue())
        for name in spec["present"]:
            self.assertIn(name, members)
        for name in spec["absent"]:
            self.assertNotIn(name, members)
        for name, body in spec["files"].items():
            if name in spec["present"] and name != db_spec["name"]:
                member, value = members[name]
                self.assertEqual(value, body.encode())
                self.assertEqual((member.uid, member.gid), (0, 0))
                self.assertEqual(stat.S_IMODE(member.mode), 0o640)
        self.assertEqual(_db_values(members[db_spec["name"]][1]),
                         sorted(db_spec["rows"]))
        self.assertEqual(members[link["name"]][1], ("symlink", link["target"]))
        target = Path(tempfile.mkdtemp())
        try:
            extract(io.BytesIO(out.getvalue()), ".", target / "out")
            self.assertEqual((target / "out" / link["name"]).readlink(),
                             Path(link["target"]))
        finally:
            shutil.rmtree(target)

    def test_source_cmd_failures_propagate(self):
        with tempfile.TemporaryDirectory() as tmp:
            valid_items = [_cmd_item("docs/readme.txt", b"body")]
            cfg = {"sources": {"agent": {
                "name": "agent",
                "source_cmd": _tar_command(valid_items, exit_code=3),
            }}}
            with self.assertRaises(Error) as caught:
                read_source(cfg, "agent", io.BytesIO())
            self.assertEqual(caught.exception.code, 1)
            self.assertIn("3", caught.exception.detail)
            fail_script = ("import sys; sys.stderr.write('swordfish-token\\n'); "
                           "sys.stdout.buffer.write(b'not-a-tar'); sys.exit(4)")
            cfg = {"sources": {"agent": {
                "name": "agent",
                "source_cmd": [sys.executable, "-c", fail_script],
            }}}
            with self.assertRaises(Error) as caught:
                read_source(cfg, "agent", io.BytesIO())
            self.assertEqual(caught.exception.code, 1)
            text = caught.exception.detail + caught.exception.action + str(caught.exception)
            self.assertNotIn("swordfish-token", text)
            cfg = {"sources": {"agent": {
                "name": "agent",
                "source_cmd": [str(Path(tmp) / "no-such-command")],
            }}}
            with self.assertRaises(Error) as caught:
                read_source(cfg, "agent", io.BytesIO())
            self.assertEqual(caught.exception.code, 1)
            self.assertIn("could not start", caught.exception.detail)

    def test_source_cmd_rejects_unsafe_streams(self):
        cases = []
        for name in EXTRACT_SPEC["unsafe_names"]:
            cases.append([_cmd_item(name, b"bad")])
        for link in EXTRACT_SPEC["unsafe_links"]:
            cases.append([_cmd_item(link["name"], symlink=link["target"])])
        cases.append([_cmd_item("base.txt", b"x"), _cmd_item("other", hardlink="base.txt")])
        cases.append([_cmd_item("note", b"one"), _cmd_item("./note", b"two")])
        cases.append([_cmd_dir("folder"), _cmd_item("folder", b"file")])
        cases.append([_cmd_dir("folder"), _cmd_dir("./folder")])
        cases.append([_cmd_item("dir", b"file"), _cmd_item("dir/child.txt", b"child")])
        cases.append([_cmd_item("dir/child.txt", b"child"), _cmd_item("dir", b"file")])
        cases.append([_cmd_item("link", symlink="dir"), _cmd_item("link/child.txt", b"child")])
        for items in cases:
            cfg = {"sources": {"agent": {
                "name": "agent",
                "source_cmd": _tar_command(items),
            }}}
            with self.assertRaises(Error) as caught:
                read_source(cfg, "agent", io.BytesIO())
            self.assertEqual(caught.exception.code, 1, items)
        cfg = {"sources": {"agent": {
            "name": "agent",
            "source_cmd": [sys.executable, "-c",
                           "import sys; sys.stdout.buffer.write(b'not a tar')"],
        }}}
        with self.assertRaises(Error) as caught:
            read_source(cfg, "agent", io.BytesIO())
        self.assertEqual(caught.exception.code, 1)


class CollectExtractTests(unittest.TestCase):
    def _safe_entries(self):
        spec = EXTRACT_SPEC
        entries = [
            {"name": spec["safe_files"][0], "data": b"top", "mode": 0o644,
             "uid": 123, "gid": 456},
            {"name": "dir", "kind": "dir", "mode": 0o750},
            {"name": spec["safe_files"][1], "data": b"inner", "mode": 0o4755,
             "uid": 123, "gid": 456},
            {"name": "dir/deep", "kind": "dir", "mode": 0o700},
            {"name": spec["safe_files"][2], "data": b"note", "mode": 0o600},
            {"name": spec["safe_link"]["name"], "kind": "symlink",
             "target": spec["safe_link"]["target"]},
            {"name": "state.db-wal", "data": b"stale-before-db"},
            {"name": spec["sqlite_db"]["name"],
             "data": _sqlite_bytes(spec["sqlite_db"]["rows"])},
            {"name": "state.db-shm", "data": b"stale-after-db"},
            {"name": "state.db-journal", "data": b"stale-after-db"},
        ]
        for name in spec["ordinary_suffix_files"]:
            if name in ("notes.txt", "notes.txt-wal"):
                continue
            entries.append({"name": name, "data": ("ordinary:" + name).encode()})
        entries.append({"name": "notes.txt-wal",
                        "data": ("ordinary:" + "notes.txt-wal").encode()})
        entries.append({"name": "notes.txt", "data": b"ordinary:notes.txt"})
        return entries

    def test_extract_safe_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = _tar_bytes(self._safe_entries())
            stream = _CountingStream(data)
            target = Path(tmp) / "new" / "out"
            extract(stream, ".", target)
            self.assertTrue(stream.saw_eof)
            spec = EXTRACT_SPEC
            self.assertEqual((target / spec["safe_files"][0]).read_bytes(), b"top")
            self.assertEqual((target / spec["safe_files"][1]).read_bytes(), b"inner")
            self.assertEqual((target / spec["safe_files"][2]).read_bytes(), b"note")
            self.assertEqual(stat.S_IMODE((target / "dir").stat().st_mode), 0o750)
            self.assertEqual(stat.S_IMODE((target / "dir/deep").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((target / spec["safe_files"][1]).stat().st_mode),
                             0o755)
            self.assertEqual((target / spec["safe_link"]["name"]).readlink(),
                             Path(spec["safe_link"]["target"]))
            self.assertIn(spec["sqlite_db"]["name"], {p.name for p in target.iterdir()})
            self.assertEqual(_db_values((target / spec["sqlite_db"]["name"]).read_bytes()),
                             sorted(spec["sqlite_db"]["rows"]))
            for name in spec["ordinary_suffix_files"]:
                self.assertEqual((target / name).read_bytes(),
                                 ("ordinary:" + name).encode())
            for path in target.rglob("*"):
                st = path.lstat()
                self.assertEqual(st.st_uid, os.getuid())
                self.assertEqual(st.st_gid, os.getgid())
            for name in spec["sidecars"]:
                self.assertFalse((target / name).exists(), name)
                self.assertFalse((target / name).is_symlink(), name)
            self.assertNotIn("state.db-wal", {p.name for p in target.iterdir()})

    def test_extract_selection_keeps_relative_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = _tar_bytes([
                {"name": "top.txt", "data": b"top"},
                {"name": "dir/inner.txt", "data": b"inner"},
                {"name": "dir/deep/note.txt", "data": b"note"},
                {"name": "dir2/other.txt", "data": b"other"},
            ])
            base = Path(tmp)
            extract(io.BytesIO(data), "dir", base / "sub")
            self.assertEqual((base / "sub/dir/inner.txt").read_bytes(), b"inner")
            self.assertEqual((base / "sub/dir/deep/note.txt").read_bytes(), b"note")
            self.assertFalse((base / "sub/top.txt").exists())
            self.assertFalse((base / "sub/dir2").exists())
            extract(io.BytesIO(data), "./dir/inner.txt", base / "file")
            self.assertEqual((base / "file/dir/inner.txt").read_bytes(), b"inner")
            self.assertFalse((base / "file/top.txt").exists())
            extract(io.BytesIO(data), "./dir/", base / "slash")
            self.assertEqual((base / "slash/dir/inner.txt").read_bytes(), b"inner")
            missing = base / "missing"
            with self.assertRaises(Error) as caught:
                extract(io.BytesIO(data), "nowhere", missing)
            self.assertEqual(caught.exception.code, 1)
            self.assertTrue(missing.is_dir())
            self.assertEqual(list(missing.iterdir()), [])

    def test_extract_target_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = _tar_bytes([{"name": "top.txt", "data": b"top"}])
            base = Path(tmp)
            nonempty = base / "nonempty"
            nonempty.mkdir()
            (nonempty / "keep.txt").write_bytes(b"keep")
            with self.assertRaises(Error) as caught:
                extract(io.BytesIO(data), ".", nonempty)
            self.assertEqual(caught.exception.code, 2)
            self.assertEqual((nonempty / "keep.txt").read_bytes(), b"keep")
            real = base / "real"
            real.mkdir()
            link = base / "link"
            os.symlink(real, link)
            with self.assertRaises(Error) as caught:
                extract(io.BytesIO(data), ".", link)
            self.assertEqual(caught.exception.code, 2)
            afile = base / "afile"
            afile.write_bytes(b"x")
            with self.assertRaises(Error) as caught:
                extract(io.BytesIO(data), ".", afile)
            self.assertEqual(caught.exception.code, 2)
            for bad_path in ("../x", "/abs", "a//b", "a/./b"):
                with self.assertRaises(Error) as caught:
                    extract(io.BytesIO(data), bad_path, base / "unused")
                self.assertEqual(caught.exception.code, 2, bad_path)

    def test_extract_rejects_unsafe_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for index, name in enumerate(EXTRACT_SPEC["unsafe_names"]):
                data = _tar_bytes([{"name": name, "data": b"bad"}])
                target = base / f"t{index}"
                with self.assertRaises(Error) as caught:
                    extract(io.BytesIO(data), ".", target)
                self.assertEqual(caught.exception.code, 77, name)
                self.assertFalse((base / "escape.txt").exists())
                self.assertFalse((base / "abs.txt").exists())

    def test_extract_rejects_unsafe_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for index, link in enumerate(EXTRACT_SPEC["unsafe_links"]):
                data = _tar_bytes([{"name": "dir", "kind": "dir"},
                                   {"name": link["name"], "kind": "symlink",
                                    "target": link["target"]}])
                with self.assertRaises(Error) as caught:
                    extract(io.BytesIO(data), ".", base / f"l{index}")
                self.assertEqual(caught.exception.code, 77, link)

    def test_extract_rejects_special_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cases = [
                [{"name": "base.txt", "data": b"x"},
                 {"name": "other", "kind": "hardlink", "target": "base.txt"}],
                [{"name": "pipe", "kind": "fifo"}],
            ]
            for index, entries in enumerate(cases):
                with self.assertRaises(Error) as caught:
                    extract(io.BytesIO(_tar_bytes(entries)), ".", base / f"s{index}")
                self.assertEqual(caught.exception.code, 77)

    def test_extract_rejects_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cases = [
                [{"name": "dup.txt", "data": b"one"},
                 {"name": "dup.txt", "data": b"two"}],
                [{"name": "alias", "kind": "symlink", "target": "top.txt"},
                 {"name": "top.txt", "data": b"top"},
                 {"name": "alias", "data": b"overwrite"}],
                [{"name": "node", "data": b"file"},
                 {"name": "node", "kind": "dir"}],
                [{"name": "node", "kind": "dir"},
                 {"name": "node", "data": b"file"}],
                [{"name": "plain", "data": b"file"},
                 {"name": "plain/child.txt", "data": b"child"}],
            ]
            for index, entries in enumerate(cases):
                target = base / f"c{index}"
                with self.assertRaises(Error) as caught:
                    extract(io.BytesIO(_tar_bytes(entries)), ".", target)
                self.assertEqual(caught.exception.code, 77, index)
            outside = base / "outside"
            outside.write_bytes(b"secret")
            with self.assertRaises(Error) as caught:
                extract(io.BytesIO(_tar_bytes([
                    {"name": "alias", "kind": "symlink", "target": "outside"},
                    {"name": "alias", "data": b"changed"},
                ])), ".", base / "c-link")
            self.assertEqual(caught.exception.code, 77)
            self.assertEqual(outside.read_bytes(), b"secret")

    def test_extract_rejects_bad_streams(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for index, blob in enumerate((b"", b"not a tar stream", b"x" * 20)):
                with self.assertRaises(Error) as caught:
                    extract(io.BytesIO(blob), ".", base / f"b{index}")
                self.assertEqual(caught.exception.code, 1)
            good = _tar_bytes([{"name": "big.bin", "data": b"a" * 6000},
                               {"name": "tail.txt", "data": b"tail"}])
            for index, cut in enumerate((len(good) - 2560, len(good) // 2, 600)):
                with self.assertRaises(Error) as caught:
                    extract(io.BytesIO(good[:cut]), ".", base / f"t{index}")
                self.assertEqual(caught.exception.code, 1, cut)


if __name__ == "__main__":
    unittest.main()
