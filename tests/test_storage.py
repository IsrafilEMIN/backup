import copy
import io
import json
import os
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import Error
import settings
import storage

SPEC = json.loads((ROOT / "spec" / "storage.json").read_text(encoding="utf-8"))
SIDS = SPEC["snapshots"]
ARCHIVE = SPEC["archive"]
CHECK_ARGS = ["check", "--read-data"]

SHEBANG = "#" + "!" + "/usr/bin/env python3\n"

FAKE_RESTIC = SHEBANG + "\n".join((
    "import json",
    "import os",
    "import sys",
    "import time",
    "",
    "plan_path = os.environ['FAKE_RESTIC_PLAN']",
    "record_path = os.environ['FAKE_RESTIC_RECORD']",
    "plan = json.loads(open(plan_path, encoding='utf-8').read())",
    "args = sys.argv[1:]",
    "stdin_data = b''",
    "if '--stdin' in args:",
    "    stdin_data = sys.stdin.buffer.read()",
    "    capture = plan.get('capture_stdin')",
    "    if capture:",
    "        with open(capture, 'wb') as handle:",
    "            handle.write(stdin_data)",
    "with open(record_path, 'a', encoding='utf-8') as handle:",
    "    handle.write(json.dumps({",
    "        'args': args,",
    "        'stdin_len': len(stdin_data),",
    "        'env': {",
    "            key: os.environ.get(key)",
    "            for key in sorted(os.environ)",
    "            if key.startswith('RESTIC_') or key in plan.get('env_keys', [])",
    "        },",
    "    }) + '\\n')",
    "command = args[0] if args else ''",
    "key = ' '.join(args)",
    "behaviors = plan.get('commands', {})",
    "behavior = behaviors.get(key, behaviors.get(command, plan.get('default', {'code': 0})))",
    "sys.stderr.write(behavior.get('stderr', ''))",
    "sys.stderr.flush()",
    "if behavior.get('dump_file'):",
    "    with open(behavior['dump_file'], 'rb') as handle:",
    "        sys.stdout.buffer.write(handle.read())",
    "    sys.stdout.buffer.flush()",
    "elif behavior.get('stdout'):",
    "    sys.stdout.write(behavior['stdout'])",
    "    sys.stdout.flush()",
    "if behavior.get('sleep'):",
    "    time.sleep(behavior['sleep'])",
    "sys.exit(behavior.get('code', 0))",
    "",
))

FAKE_READER = "\n".join((
    "import json",
    "import os",
    "import sys",
    "import time",
    "",
    "plan = json.loads(open(os.environ['FAKE_READER_PLAN'], encoding='utf-8').read())",
    "with open(os.environ['FAKE_READER_RECORD'], 'a', encoding='utf-8') as handle:",
    "    handle.write(json.dumps({'argv': sys.argv[1:]}) + '\\n')",
    "sys.stderr.write(plan.get('stderr', ''))",
    "sys.stderr.flush()",
    "sys.stdout.buffer.write(plan.get('data', '').encode('utf-8'))",
    "sys.stdout.buffer.flush()",
    "if plan.get('sleep'):",
    "    time.sleep(plan['sleep'])",
    "sys.exit(plan.get('code', 0))",
    "",
))

BASE_CONFIG = {
    "repo": "repository",
    "password_file": "private/password",
    "sources": [
        {"name": "notes", "path": "input"},
        {"name": "photos", "path": "input2"},
    ],
    "data_dir": "state",
    "status_file": "published/backup.json",
    "log_days": 30,
}

PROMOTED = {
    "save_at": "2026-12-01T20:00:00Z",
    "save_ok": True,
    "read_ok": True,
    "snapshot": SIDS["first"],
    "staged_snapshot": None,
    "staged_at": "2026-12-01T20:00:00Z",
    "check_at": "2026-12-01T20:00:10Z",
    "check_ok": True,
    "good_at": "2026-12-01T20:00:10Z",
    "good_snapshot": SIDS["first"],
    "promoted_at": "2026-12-01T20:00:10Z",
}


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        restic = self.bin / "restic"
        restic.write_text(FAKE_RESTIC, encoding="utf-8")
        restic.chmod(0o755)
        self.reader = self.dir / "reader.py"
        self.reader.write_text(FAKE_READER, encoding="utf-8")
        self.password = self.dir / "private" / "password"
        self.password.parent.mkdir(mode=0o700)
        self.password.parent.chmod(0o700)
        self.password.write_text("example-password\n", encoding="utf-8")
        self.password.chmod(0o600)
        self.config = self.dir / "config.yml"
        self.base = copy.deepcopy(BASE_CONFIG)
        self.cfg = self.load_config(self.base)
        self.plan_path = self.dir / "restic_plan.json"
        self.record_path = self.dir / "restic_calls.jsonl"
        self.reader_plan_path = self.dir / "reader_plan.json"
        self.reader_record_path = self.dir / "reader_calls.jsonl"
        self.set_restic_plan()
        self.set_reader_plan()
        self.env = mock.patch.dict(
            os.environ,
            {
                "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
                "FAKE_RESTIC_PLAN": str(self.plan_path),
                "FAKE_RESTIC_RECORD": str(self.record_path),
                "FAKE_READER_PLAN": str(self.reader_plan_path),
                "FAKE_READER_RECORD": str(self.reader_record_path),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        real_read_command = storage._read_command

        def fake_read_command(cfg, name):
            return [sys.executable, str(self.reader), *real_read_command(cfg, name)[2:]]

        self.reader_patch = mock.patch.object(storage, "_read_command", fake_read_command)
        self.reader_patch.start()
        self.addCleanup(self.reader_patch.stop)
        self.commits = []

    def load_config(self, data):
        self.config.write_text(json.dumps(data), encoding="utf-8")
        return settings.load(str(self.config))

    def set_restic_plan(self, commands=None, **extra):
        plan = {
            "commands": commands or {},
            "env_keys": ["RESTIC_REPOSITORY", "RESTIC_PASSWORD_FILE"],
        }
        plan.update(extra)
        self.plan_path.write_text(json.dumps(plan), encoding="utf-8")

    def set_reader_plan(self, data="", code=0, stderr="", **extra):
        plan = {"data": data, "code": code, "stderr": stderr}
        plan.update(extra)
        self.reader_plan_path.write_text(json.dumps(plan), encoding="utf-8")

    def reader_calls(self):
        if not self.reader_record_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.reader_record_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def restic_calls(self):
        if not self.record_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.record_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def clear_calls(self):
        for path in (self.record_path, self.reader_record_path):
            if path.exists():
                path.unlink()

    def summary(self, sid):
        return json.dumps({"message_type": "summary", "snapshot_id": sid}) + "\n"

    def tag_output(self, old, new):
        changed = {"message_type": "changed", "old_snapshot_id": old, "new_snapshot_id": new}
        summary = {"message_type": "summary", "changed_snapshots": 1}
        return json.dumps(changed) + "\n" + json.dumps(summary) + "\n"

    def tag_key(self, name, sid):
        return f"tag --json --add good:{name} --remove staging:{name} {sid}"

    def make_state(self, notes=None, photos=None):
        state = {
            "started_at": "2026-01-01T00:00:00Z",
            "sources": {"notes": {}, "photos": {}},
            "failures": {
                "old:notes": {
                    "id": "old:notes",
                    "text": "old failure",
                    "do": "fix it",
                    "since": "2026-01-01T00:00:00Z",
                }
            },
            "extra": "keep",
        }
        if notes is not None:
            state["sources"]["notes"] = notes
        if photos is not None:
            state["sources"]["photos"] = photos
        return state

    def committer(self, state):
        saved = self.commits

        def commit():
            saved.append(copy.deepcopy(state))

        return commit

    def tar_bytes(self, files):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name, content in files.items():
                data = content.encode("utf-8")
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    def write_dump(self, files, name="dump.tar"):
        path = self.dir / name
        path.write_bytes(self.tar_bytes(files))
        return str(path)

    def test_init_new_and_empty_local_repo(self):
        for label, create in (("missing folder", False), ("empty folder", True)):
            with self.subTest(label=label):
                self.clear_calls()
                repo = self.dir / ("repo-empty" if create else "repo-missing")
                if create:
                    repo.mkdir()
                self.base["repo"] = str(repo)
                self.base["password_file"] = str(self.password)
                self.base["sources"] = [{"name": "notes", "path": str(self.dir / "input")}]
                cfg = self.load_config(self.base)
                self.set_restic_plan({"init": {"code": 0}})
                state = self.make_state()
                result = storage.execute(cfg, "init", [], state, self.committer(state))
                self.assertEqual(result, {"command": "init", "ok": True})
                calls = self.restic_calls()
                self.assertEqual([call["args"] for call in calls], [["init"]])
                self.assertEqual(
                    calls[0]["env"],
                    {
                        "RESTIC_PASSWORD_FILE": str(self.password),
                        "RESTIC_REPOSITORY": str(repo),
                    },
                )

    def test_init_refuses_non_empty_or_non_folder_local_paths(self):
        non_empty = self.dir / "non-empty"
        non_empty.mkdir()
        (non_empty / "example.txt").write_text("data", encoding="utf-8")
        restic_like = self.dir / "restic-like"
        restic_like.mkdir()
        (restic_like / "config").write_text("{}", encoding="utf-8")
        regular = self.dir / "regular-file"
        regular.write_text("data", encoding="utf-8")
        for label, repo in (
            ("non-empty folder", non_empty),
            ("already restic folder", restic_like),
            ("regular file", regular),
        ):
            with self.subTest(label=label):
                self.clear_calls()
                data = copy.deepcopy(BASE_CONFIG)
                data["repo"] = str(repo)
                data["password_file"] = str(self.password)
                data["sources"] = [{"name": "notes", "path": str(self.dir / "input")}]
                cfg = self.load_config(data)
                self.set_restic_plan({"init": {"code": 0}})
                state = self.make_state()
                with self.assertRaises(Error) as caught:
                    storage.execute(cfg, "init", [], state, self.committer(state))
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("not empty or is not a folder", caught.exception.detail)
                self.assertNotIn(str(repo), caught.exception.detail)
                self.assertEqual(self.restic_calls(), [])

    def test_init_remote_repo_and_already_initialized(self):
        data = copy.deepcopy(BASE_CONFIG)
        data["repo"] = "sftp:backup.example:/srv/repo"
        data["password_file"] = str(self.password)
        data["sources"] = [{"name": "notes", "path": str(self.dir / "input")}]
        cfg = self.load_config(data)
        self.set_restic_plan({"init": {"code": 0}})
        state = self.make_state()
        result = storage.execute(cfg, "init", [], state, self.committer(state))
        self.assertEqual(result, {"command": "init", "ok": True})
        calls = self.restic_calls()
        self.assertEqual([call["args"] for call in calls], [["init"]])
        self.assertEqual(calls[0]["env"]["RESTIC_REPOSITORY"], "sftp:backup.example:/srv/repo")
        self.clear_calls()
        self.set_restic_plan(
            {
                "init": {
                    "code": 1,
                    "stderr": "Fatal: create repository at sftp:backup.example:/srv/repo failed: config file already exists",
                }
            }
        )
        with self.assertRaises(Error) as caught:
            storage.execute(cfg, "init", [], state, self.committer(state))
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("already initialized", caught.exception.detail)
        self.assertNotIn("sftp:backup.example", caught.exception.detail)

    def test_init_failures(self):
        cases = [
            {"code": 1, "stderr": "Fatal: config file already exists", "exit": 2},
            {
                "code": 1,
                "stderr": "ssh: connect to host backup.example.com port 22: Connection refused",
                "exit": 69,
            },
            {"code": 12, "stderr": "Fatal: wrong password", "exit": 78},
            {"code": 1, "stderr": "mkdir /srv/repo: permission denied", "exit": 69},
        ]
        for index, case in enumerate(cases):
            with self.subTest(index=index, exit=case["exit"]):
                self.clear_calls()
                data = copy.deepcopy(BASE_CONFIG)
                data["repo"] = str(self.dir / f"repo-new-{index}")
                data["password_file"] = str(self.password)
                data["sources"] = [{"name": "notes", "path": str(self.dir / "input")}]
                cfg = self.load_config(data)
                self.set_restic_plan({"init": {"code": case["code"], "stderr": case["stderr"]}})
                state = self.make_state()
                with self.assertRaises(Error) as caught:
                    storage.execute(cfg, "init", [], state, self.committer(state))
                self.assertEqual(caught.exception.code, case["exit"])
                self.assertNotIn(case["stderr"], caught.exception.detail)
                self.assertNotIn("/srv/repo", caught.exception.detail)
                self.assertEqual(len(self.restic_calls()), 1)

    def test_init_missing_restic_or_password(self):
        empty_bin = self.dir / "empty-bin"
        empty_bin.mkdir()
        data = copy.deepcopy(BASE_CONFIG)
        data["repo"] = str(self.dir / "repo-new")
        data["password_file"] = str(self.password)
        data["sources"] = [{"name": "notes", "path": str(self.dir / "input")}]
        cfg = self.load_config(data)
        with mock.patch.dict(os.environ, {"PATH": str(empty_bin)}):
            state = self.make_state()
            with self.assertRaises(Error) as caught:
                storage.execute(cfg, "init", [], state, self.committer(state))
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("restic is not installed", caught.exception.detail)
        self.password.unlink()
        state = self.make_state()
        with self.assertRaises(Error) as caught:
            storage.execute(cfg, "init", [], state, self.committer(state))
        self.assertEqual(caught.exception.code, 78)
        self.assertEqual(self.restic_calls(), [])

    def test_unlock_success(self):
        self.set_restic_plan({"unlock": {"code": 0}})
        state = self.make_state()
        result = storage.execute(self.cfg, "unlock", [], state, self.committer(state))
        self.assertEqual(result, {"command": "unlock", "ok": True})
        calls = self.restic_calls()
        self.assertEqual([call["args"] for call in calls], [["unlock"]])
        self.assertEqual(
            calls[0]["env"],
            {
                "RESTIC_PASSWORD_FILE": self.cfg["password_file"],
                "RESTIC_REPOSITORY": self.cfg["repo"],
            },
        )

    def test_unlock_errors(self):
        for case in SPEC["restic_errors"]:
            with self.subTest(case=case["name"]):
                self.clear_calls()
                self.set_restic_plan({"unlock": {"code": case["code"], "stderr": case["stderr"]}})
                state = self.make_state()
                with self.assertRaises(Error) as caught:
                    storage.execute(self.cfg, "unlock", [], state, self.committer(state))
                self.assertEqual(caught.exception.code, case["exit"])
                self.assertNotIn(case["stderr"], caught.exception.detail)
                self.assertNotIn("backup.example.com", caught.exception.detail)
                self.assertNotIn("example-password", caught.exception.detail)

    def test_unlock_missing_restic(self):
        empty_bin = self.dir / "empty-bin"
        empty_bin.mkdir()
        state = self.make_state()
        with mock.patch.dict(os.environ, {"PATH": str(empty_bin)}):
            with self.assertRaises(Error) as caught:
                storage.execute(self.cfg, "unlock", [], state, self.committer(state))
        self.assertEqual(caught.exception.code, 78)

    def test_inherited_restic_environment_cannot_override_config(self):
        inherited = {
            "RESTIC_REPOSITORY": "sftp:inherited.example:/wrong",
            "RESTIC_PASSWORD": "example-wrong-password",
            "RESTIC_PASSWORD_FILE": str(self.dir / "wrong-password"),
            "RESTIC_PASSWORD_COMMAND": "echo wrong",
            "RESTIC_REPOSITORY_FILE": str(self.dir / "wrong-repo"),
            "RESTIC_CACHE_DIR": str(self.dir / "wrong-cache"),
        }
        self.set_restic_plan({"unlock": {"code": 0}}, env_keys=list(inherited))
        state = self.make_state()
        with mock.patch.dict(os.environ, inherited):
            storage.execute(self.cfg, "unlock", [], state, self.committer(state))
        recorded = self.restic_calls()[0]["env"]
        self.assertEqual(
            recorded,
            {
                "RESTIC_PASSWORD_FILE": self.cfg["password_file"],
                "RESTIC_REPOSITORY": self.cfg["repo"],
            },
        )

    def test_save_success_and_durable_proof(self):
        sid = SIDS["second"]
        capture = self.dir / "captured.tar"
        self.set_reader_plan(data="example-archive-bytes")
        self.set_restic_plan(
            {"backup": {"code": 0, "stdout": self.summary(sid)}},
            capture_stdin=str(capture),
        )
        state = self.make_state(
            {
                "good_at": "2026-12-01T00:00:00Z",
                "good_snapshot": SIDS["first"],
                "restore_at": "2026-12-02T00:00:00Z",
                "marker": 7,
            }
        )
        commit = self.committer(state)
        result = storage.execute(self.cfg, "save", ["notes"], state, commit)
        self.assertEqual(result["command"], "save")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["source"], "notes")
        self.assertEqual(result["snapshot"], sid)
        self.assertEqual(result["tag"], "staging:notes")
        self.assertTrue(result["save_at"].endswith("Z"))
        self.assertEqual(capture.read_bytes(), b"example-archive-bytes")
        calls = self.restic_calls()
        self.assertEqual(len(calls), 1)
        filename = ARCHIVE["stdin_filename"].format(name="notes")
        self.assertEqual(
            calls[0]["args"],
            ["backup", "--json", "--stdin", "--stdin-filename", filename, "--tag", "staging:notes"],
        )
        self.assertEqual(calls[0]["stdin_len"], len(b"example-archive-bytes"))
        self.assertEqual(
            calls[0]["env"],
            {
                "RESTIC_PASSWORD_FILE": self.cfg["password_file"],
                "RESTIC_REPOSITORY": self.cfg["repo"],
            },
        )
        self.assertEqual(
            self.reader_calls(),
            [{"argv": ["read", "notes", "--config", self.cfg["_config"]]}],
        )
        entry = state["sources"]["notes"]
        self.assertIs(entry["save_ok"], True)
        self.assertIs(entry["read_ok"], True)
        self.assertEqual(entry["snapshot"], sid)
        self.assertEqual(entry["staged_snapshot"], sid)
        self.assertEqual(entry["save_at"], result["save_at"])
        self.assertEqual(entry["staged_at"], result["save_at"])
        self.assertIs(entry["check_ok"], False)
        self.assertEqual(entry["good_at"], "2026-12-01T00:00:00Z")
        self.assertEqual(entry["good_snapshot"], SIDS["first"])
        self.assertEqual(entry["restore_at"], "2026-12-02T00:00:00Z")
        self.assertEqual(entry["marker"], 7)
        self.assertEqual(state["failures"]["old:notes"]["id"], "old:notes")
        self.assertEqual(state["extra"], "keep")
        self.assertGreaterEqual(len(self.commits), 2)
        first = self.commits[0]["sources"]["notes"]
        self.assertIs(first["save_ok"], False)
        self.assertIs(first["read_ok"], False)
        self.assertIsNone(first["staged_snapshot"])
        self.assertIs(first["check_ok"], False)
        self.assertEqual(first["good_at"], "2026-12-01T00:00:00Z")
        last = self.commits[-1]["sources"]["notes"]
        self.assertIs(last["save_ok"], True)
        self.assertEqual(last["staged_snapshot"], sid)

    def test_save_read_failure_never_promotes_or_allows_forget(self):
        sid = SIDS["second"]
        self.set_reader_plan(
            data="partial-bytes",
            code=1,
            stderr="cannot read /private/example/secret.txt",
        )
        self.set_restic_plan({"backup": {"code": 0, "stdout": self.summary(sid)}})
        state = self.make_state(
            {
                "good_at": "2026-12-01T00:00:00Z",
                "good_snapshot": SIDS["first"],
                "restore_at": "2026-12-02T00:00:00Z",
                "marker": 1,
            }
        )
        commit = self.committer(state)
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "save", ["notes"], state, commit)
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("reading notes failed (exit 1)", caught.exception.detail)
        self.assertNotIn("secret.txt", caught.exception.detail)
        self.assertNotIn("/private", caught.exception.detail)
        entry = state["sources"]["notes"]
        self.assertIs(entry["save_ok"], False)
        self.assertIs(entry["read_ok"], False)
        self.assertEqual(entry["snapshot"], sid)
        self.assertIsNone(entry["staged_snapshot"])
        self.assertIs(entry["check_ok"], False)
        self.assertEqual(entry["good_at"], "2026-12-01T00:00:00Z")
        self.assertEqual(entry["good_snapshot"], SIDS["first"])
        self.assertEqual(entry["marker"], 1)
        self.assertEqual(self.commits[-1]["sources"]["notes"]["save_ok"], False)
        self.assertEqual(state["failures"]["old:notes"]["id"], "old:notes")

        self.clear_calls()
        self.set_restic_plan({"check": {"code": 0}})
        result = storage.execute(self.cfg, "check", ["all"], state, commit)
        self.assertEqual(result["promoted"], [])
        self.assertEqual([call["args"] for call in self.restic_calls()], [CHECK_ARGS])
        self.assertEqual(state["sources"]["notes"]["good_snapshot"], SIDS["first"])
        self.assertIsNone(state["sources"]["notes"]["staged_snapshot"])

        self.clear_calls()
        with self.assertRaises(Error) as refused:
            storage.execute(self.cfg, "forget", ["notes"], state, commit)
        self.assertEqual(refused.exception.code, 2)
        self.assertEqual(self.restic_calls(), [])

    def test_save_restic_failures_invalidate_proof(self):
        for case in SPEC["restic_errors"]:
            with self.subTest(case=case["name"]):
                self.clear_calls()
                self.set_reader_plan(data="example-archive-bytes")
                self.set_restic_plan(
                    {"backup": {"code": case["code"], "stderr": case["stderr"]}}
                )
                state = self.make_state(
                    dict(
                        PROMOTED,
                        restore_at="2026-12-02T00:00:00Z",
                        marker=3,
                    )
                )
                commit = self.committer(state)
                with self.assertRaises(Error) as caught:
                    storage.execute(self.cfg, "save", ["notes"], state, commit)
                self.assertEqual(caught.exception.code, case["exit"], case["name"])
                self.assertNotIn(case["stderr"], caught.exception.detail)
                self.assertNotIn("backup.example.com", caught.exception.detail)
                entry = state["sources"]["notes"]
                self.assertIs(entry["save_ok"], False)
                self.assertIsNone(entry["staged_snapshot"])
                self.assertIsNone(entry["snapshot"])
                self.assertIs(entry["check_ok"], False)
                self.assertEqual(entry["good_at"], PROMOTED["good_at"])
                self.assertEqual(entry["good_snapshot"], PROMOTED["good_snapshot"])
                self.assertEqual(entry["restore_at"], "2026-12-02T00:00:00Z")
                self.assertEqual(entry["marker"], 3)
                self.assertIs(self.commits[-1]["sources"]["notes"]["save_ok"], False)
                self.assertEqual(state["failures"]["old:notes"]["id"], "old:notes")

                self.clear_calls()
                with self.assertRaises(Error) as refused:
                    storage.execute(self.cfg, "forget", ["notes"], state, commit)
                self.assertEqual(refused.exception.code, 2)
                self.assertEqual(self.restic_calls(), [])

    def test_save_missing_snapshot_id_invalidates(self):
        self.set_reader_plan(data="example-archive-bytes")
        self.set_restic_plan({"backup": {"code": 0, "stdout": "no summary here\n"}})
        state = self.make_state(dict(PROMOTED))
        commit = self.committer(state)
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "save", ["notes"], state, commit)
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("did not report a snapshot id", caught.exception.detail)
        entry = state["sources"]["notes"]
        self.assertIs(entry["save_ok"], False)
        self.assertIs(entry["read_ok"], True)
        self.assertIsNone(entry["snapshot"])
        self.assertIsNone(entry["staged_snapshot"])
        self.assertIs(entry["check_ok"], False)
        self.assertEqual(entry["good_at"], PROMOTED["good_at"])
        self.assertIs(self.commits[-1]["sources"]["notes"]["save_ok"], False)
        with self.assertRaises(Error) as refused:
            storage.execute(self.cfg, "forget", ["notes"], state, commit)
        self.assertEqual(refused.exception.code, 2)

    def test_save_merges_repo_env_and_redacts_secrets(self):
        env_file = self.dir / "repo.env"
        env_file.write_text("EXAMPLE_TOKEN=example-token-value\n", encoding="utf-8")
        env_file.chmod(0o600)
        data = copy.deepcopy(BASE_CONFIG)
        data["repo"] = str(self.dir / "repository")
        data["password_file"] = str(self.password)
        data["repo_env"] = str(env_file)
        data["sources"] = [{"name": "notes", "path": str(self.dir / "input")}]
        cfg = self.load_config(data)
        self.set_reader_plan(data="example-archive-bytes")
        self.set_restic_plan(
            {
                "backup": {
                    "code": 1,
                    "stderr": "Fatal: authentication failed for example-token-value",
                }
            },
            env_keys=["EXAMPLE_TOKEN"],
        )
        state = self.make_state()
        with self.assertRaises(Error) as caught:
            storage.execute(cfg, "save", ["notes"], state, self.committer(state))
        self.assertEqual(caught.exception.code, 1)
        self.assertNotIn("example-token-value", caught.exception.detail)
        self.assertNotIn("authentication failed", caught.exception.detail)
        self.assertNotIn("example-token-value", json.dumps(state))
        calls = self.restic_calls()
        self.assertEqual(calls[0]["env"]["EXAMPLE_TOKEN"], "example-token-value")
        self.assertEqual(calls[0]["env"]["RESTIC_REPOSITORY"], cfg["repo"])
        self.assertEqual(calls[0]["env"]["RESTIC_PASSWORD_FILE"], cfg["password_file"])

    def test_save_missing_password_invalidates_before_snapshot(self):
        self.password.write_text("", encoding="utf-8")
        state = self.make_state(dict(PROMOTED))
        commit = self.committer(state)
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "save", ["notes"], state, commit)
        self.assertEqual(caught.exception.code, 78)
        entry = state["sources"]["notes"]
        self.assertIs(entry["save_ok"], False)
        self.assertIsNone(entry["snapshot"])
        self.assertIsNone(entry["staged_snapshot"])
        self.assertIs(entry["check_ok"], False)
        self.assertEqual(entry["good_at"], PROMOTED["good_at"])
        self.assertEqual(len(self.commits), 1)
        self.assertIs(self.commits[0]["sources"]["notes"]["save_ok"], False)
        self.assertEqual(self.restic_calls(), [])
        self.assertEqual(self.reader_calls(), [])
        with self.assertRaises(Error) as refused:
            storage.execute(self.cfg, "forget", ["notes"], state, commit)
        self.assertEqual(refused.exception.code, 2)

    def test_save_unknown_source_does_not_touch_state(self):
        state = self.make_state(dict(PROMOTED))
        before = copy.deepcopy(state)
        commit = self.committer(state)
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "save", ["ghost"], state, commit)
        self.assertEqual(caught.exception.code, 78)
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])
        self.assertEqual(self.restic_calls(), [])
        self.assertEqual(self.reader_calls(), [])

    def test_save_reader_start_failure_invalidates(self):
        state = self.make_state(dict(PROMOTED))
        commit = self.committer(state)
        missing = str(self.dir / "missing-reader")
        with mock.patch.object(storage, "_read_command", return_value=[missing]):
            with self.assertRaises(Error) as caught:
                storage.execute(self.cfg, "save", ["notes"], state, commit)
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("starting the reader for notes failed", caught.exception.detail)
        self.assertNotIn(missing, caught.exception.detail)
        self.assertIs(state["sources"]["notes"]["save_ok"], False)
        self.assertIsNone(state["sources"]["notes"]["staged_snapshot"])
        self.assertEqual(len(self.commits), 1)
        self.assertIs(self.commits[0]["sources"]["notes"]["save_ok"], False)
        self.assertEqual(self.restic_calls(), [])

    def test_save_missing_restic_kills_reader(self):
        empty_bin = self.dir / "empty-bin"
        empty_bin.mkdir()
        self.set_reader_plan(data="example-archive-bytes", sleep=30)
        state = self.make_state(dict(PROMOTED))
        commit = self.committer(state)
        started = time.monotonic()
        with mock.patch.dict(os.environ, {"PATH": str(empty_bin)}):
            with self.assertRaises(Error) as caught:
                storage.execute(self.cfg, "save", ["notes"], state, commit)
        elapsed = time.monotonic() - started
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("restic is not installed", caught.exception.detail)
        self.assertLess(elapsed, 2)
        self.assertIs(state["sources"]["notes"]["save_ok"], False)
        self.assertEqual(len(self.commits), 1)
        self.assertIs(self.commits[0]["sources"]["notes"]["save_ok"], False)

    def test_check_all_empty_state_existing_repo(self):
        state = {
            "started_at": "2026-01-01T00:00:00Z",
            "sources": {"notes": {}},
            "failures": {},
            "extra": "keep",
        }
        before = copy.deepcopy(state)
        commit = self.committer(state)
        self.set_restic_plan({"check": {"code": 0}})
        result = storage.execute(self.cfg, "check", ["all"], state, commit)
        self.assertEqual(result, {"command": "check", "ok": True, "target": "all", "promoted": []})
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])
        self.assertEqual([call["args"] for call in self.restic_calls()], [CHECK_ARGS])

    def test_check_all_promotes_only_proved_and_handles_new_id(self):
        staged = {
            "good_at": "2026-12-01T00:00:00Z",
            "good_snapshot": SIDS["first"],
            "restore_at": "2026-12-02T00:00:00Z",
            "marker": 5,
            "save_ok": True,
            "read_ok": True,
            "snapshot": SIDS["second"],
            "staged_snapshot": SIDS["second"],
            "staged_at": "2026-12-03T00:00:00Z",
            "check_ok": False,
        }
        failed = {
            "save_ok": False,
            "read_ok": False,
            "snapshot": SIDS["third"],
            "staged_snapshot": None,
            "check_ok": False,
            "marker": 6,
        }
        state = self.make_state(staged, failed)
        commit = self.committer(state)
        tag_key = self.tag_key("notes", SIDS["second"])
        self.set_restic_plan(
            {
                "check": {"code": 0},
                tag_key: {"code": 0, "stdout": self.tag_output(SIDS["second"], SIDS["fourth"])},
            }
        )
        result = storage.execute(self.cfg, "check", ["all"], state, commit)
        self.assertEqual(
            result,
            {
                "command": "check",
                "ok": True,
                "target": "all",
                "promoted": [{"source": "notes", "snapshot": SIDS["fourth"]}],
            },
        )
        entry = state["sources"]["notes"]
        self.assertIs(entry["check_ok"], True)
        self.assertEqual(entry["good_snapshot"], SIDS["fourth"])
        self.assertEqual(entry["snapshot"], SIDS["fourth"])
        self.assertIsNone(entry["staged_snapshot"])
        self.assertEqual(entry["check_at"], entry["good_at"])
        self.assertEqual(entry["promoted_at"], entry["good_at"])
        self.assertTrue(entry["good_at"].endswith("Z"))
        self.assertNotEqual(entry["good_at"], "2026-12-01T00:00:00Z")
        self.assertEqual(entry["restore_at"], "2026-12-02T00:00:00Z")
        self.assertEqual(entry["marker"], 5)
        self.assertEqual(state["sources"]["photos"], failed)
        self.assertEqual(state["failures"]["old:notes"]["id"], "old:notes")
        self.assertEqual(state["started_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(state["extra"], "keep")
        self.assertEqual(self.commits[-1], state)
        calls = self.restic_calls()
        self.assertEqual([call["args"] for call in calls], [CHECK_ARGS, tag_key.split()])

    def test_check_all_partial_promotion_failure_keeps_durable_progress(self):
        notes = {
            "save_ok": True,
            "read_ok": True,
            "snapshot": SIDS["first"],
            "staged_snapshot": SIDS["first"],
            "check_ok": False,
        }
        photos = {
            "save_ok": True,
            "read_ok": True,
            "snapshot": SIDS["second"],
            "staged_snapshot": SIDS["second"],
            "check_ok": False,
        }
        state = self.make_state(notes, photos)
        commit = self.committer(state)
        notes_tag = self.tag_key("notes", SIDS["first"])
        photos_tag = self.tag_key("photos", SIDS["second"])
        self.set_restic_plan(
            {
                "check": {"code": 0},
                notes_tag: {"code": 0, "stdout": self.tag_output(SIDS["first"], SIDS["third"])},
                photos_tag: {"code": 1, "stderr": "tag command failed"},
            }
        )
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "check", ["all"], state, commit)
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("photos", caught.exception.detail)
        self.assertNotIn("tag command failed", caught.exception.detail)
        promoted = state["sources"]["notes"]
        self.assertIs(promoted["check_ok"], True)
        self.assertEqual(promoted["good_snapshot"], SIDS["third"])
        self.assertEqual(promoted["snapshot"], SIDS["third"])
        self.assertIsNone(promoted["staged_snapshot"])
        failed = state["sources"]["photos"]
        self.assertIs(failed["check_ok"], False)
        self.assertNotIn("good_at", failed)
        self.assertEqual(failed["staged_snapshot"], SIDS["second"])
        self.assertEqual(state["failures"]["old:notes"]["id"], "old:notes")
        self.assertEqual(self.commits[-1], state)
        self.assertEqual(len(self.restic_calls()), 3)

    def test_check_all_failed_check_invalidates_forget(self):
        notes = dict(PROMOTED)
        photos = {
            "save_ok": True,
            "read_ok": True,
            "snapshot": SIDS["second"],
            "staged_snapshot": SIDS["second"],
            "check_ok": False,
        }
        state = self.make_state(notes, photos)
        commit = self.committer(state)
        self.set_restic_plan(
            {
                "check": {
                    "code": 1,
                    "stderr": "ssh: connect to host backup.example.com port 22: Connection refused",
                }
            }
        )
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "check", ["all"], state, commit)
        self.assertEqual(caught.exception.code, 69)
        self.assertIn("could not be reached", caught.exception.detail)
        self.assertNotIn("backup.example.com", caught.exception.detail)
        self.assertIs(state["sources"]["notes"]["check_ok"], False)
        self.assertIs(state["sources"]["photos"]["check_ok"], False)
        self.assertEqual(state["sources"]["notes"]["good_snapshot"], SIDS["first"])
        self.assertEqual(state["sources"]["photos"]["staged_snapshot"], SIDS["second"])
        self.assertEqual(self.commits[-1], state)
        self.assertEqual([call["args"] for call in self.restic_calls()], [CHECK_ARGS])
        self.clear_calls()
        for name in ("notes", "photos"):
            with self.subTest(name=name):
                with self.assertRaises(Error) as refused:
                    storage.execute(self.cfg, "forget", [name], state, commit)
                self.assertEqual(refused.exception.code, 2)
        self.assertEqual(self.restic_calls(), [])

    def test_check_all_renews_already_promoted_proof(self):
        entry = dict(PROMOTED, check_ok=False, check_at="2026-12-01T20:00:10Z")
        state = self.make_state(entry)
        commit = self.committer(state)
        self.set_restic_plan({"check": {"code": 0}})
        result = storage.execute(self.cfg, "check", ["all"], state, commit)
        self.assertEqual(result["promoted"], [])
        updated = state["sources"]["notes"]
        self.assertIs(updated["check_ok"], True)
        self.assertNotEqual(updated["check_at"], "2026-12-01T20:00:10Z")
        self.assertEqual(updated["good_snapshot"], SIDS["first"])
        self.assertEqual(self.commits[-1], state)
        self.assertEqual([call["args"] for call in self.restic_calls()], [CHECK_ARGS])

    def test_check_id_promotes_exact_and_prefix(self):
        for label, target in (("exact", SIDS["second"]), ("prefix", SIDS["second"][:12])):
            with self.subTest(label=label):
                self.clear_calls()
                entry = {
                    "save_ok": True,
                    "read_ok": True,
                    "snapshot": SIDS["second"],
                    "staged_snapshot": SIDS["second"],
                    "staged_at": "2026-12-03T00:00:00Z",
                    "check_ok": False,
                    "marker": 9,
                }
                state = self.make_state(entry)
                commit = self.committer(state)
                tag_key = self.tag_key("notes", SIDS["second"])
                self.set_restic_plan(
                    {
                        "check": {"code": 0},
                        tag_key: {"code": 0, "stdout": self.tag_output(SIDS["second"], SIDS["fourth"])},
                    }
                )
                result = storage.execute(self.cfg, "check", [target], state, commit)
                self.assertEqual(
                    result,
                    {
                        "command": "check",
                        "ok": True,
                        "target": target,
                        "source": "notes",
                        "promoted": [{"source": "notes", "snapshot": SIDS["fourth"]}],
                    },
                )
                updated = state["sources"]["notes"]
                self.assertEqual(updated["good_snapshot"], SIDS["fourth"])
                self.assertEqual(updated["snapshot"], SIDS["fourth"])
                self.assertIsNone(updated["staged_snapshot"])
                self.assertIs(updated["check_ok"], True)
                self.assertEqual(updated["marker"], 9)
                self.assertEqual(self.commits[-1], state)
                self.assertEqual(
                    [call["args"] for call in self.restic_calls()],
                    [CHECK_ARGS, tag_key.split()],
                )

    def test_check_id_unknown_or_failed_proof_never_promotes(self):
        state = self.make_state()
        commit = self.committer(state)
        self.set_restic_plan({"check": {"code": 0}})
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "check", ["deadbeefdeadbeef"], state, commit)
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("no save proof", caught.exception.detail)
        self.assertEqual(self.commits, [])
        self.assertEqual([call["args"] for call in self.restic_calls()], [CHECK_ARGS])

        self.clear_calls()
        failed = {
            "save_ok": False,
            "read_ok": False,
            "snapshot": SIDS["second"],
            "staged_snapshot": None,
            "check_ok": False,
            "marker": 2,
        }
        state = self.make_state(failed)
        commit = self.committer(state)
        self.set_restic_plan({"check": {"code": 0}})
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "check", [SIDS["second"]], state, commit)
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("no complete read and save proof", caught.exception.detail)
        updated = state["sources"]["notes"]
        self.assertIs(updated["check_ok"], False)
        self.assertTrue(updated["check_at"].endswith("Z"))
        self.assertIsNone(updated["staged_snapshot"])
        self.assertEqual(updated["marker"], 2)
        self.assertEqual(self.commits[-1], state)
        self.assertEqual([call["args"] for call in self.restic_calls()], [CHECK_ARGS])

        self.clear_calls()
        old_good = {
            "save_ok": False,
            "read_ok": False,
            "snapshot": None,
            "staged_snapshot": None,
            "check_ok": False,
            "good_snapshot": SIDS["first"],
            "good_at": "2026-12-01T00:00:00Z",
        }
        state = self.make_state(old_good)
        commit = self.committer(state)
        self.set_restic_plan({"check": {"code": 0}})
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "check", [SIDS["first"]], state, commit)
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("not a good copy", caught.exception.detail)
        self.assertIs(state["sources"]["notes"]["check_ok"], False)
        self.assertEqual([call["args"] for call in self.restic_calls()], [CHECK_ARGS])

    def test_check_id_existing_good_renews_check_proof(self):
        entry = dict(PROMOTED, check_ok=False, check_at="2026-12-01T20:00:10Z", marker=4)
        state = self.make_state(entry)
        commit = self.committer(state)
        self.set_restic_plan({"check": {"code": 0}})
        result = storage.execute(self.cfg, "check", [SIDS["first"]], state, commit)
        self.assertEqual(
            result,
            {
                "command": "check",
                "ok": True,
                "target": SIDS["first"],
                "source": "notes",
                "promoted": [],
            },
        )
        updated = state["sources"]["notes"]
        self.assertIs(updated["check_ok"], True)
        self.assertNotEqual(updated["check_at"], "2026-12-01T20:00:10Z")
        self.assertEqual(updated["good_at"], PROMOTED["good_at"])
        self.assertEqual(updated["marker"], 4)
        self.assertEqual(self.commits[-1], state)
        self.assertEqual([call["args"] for call in self.restic_calls()], [CHECK_ARGS])

    def test_check_id_tag_failure_marks_failed(self):
        entry = {
            "save_ok": True,
            "read_ok": True,
            "snapshot": SIDS["second"],
            "staged_snapshot": SIDS["second"],
            "check_ok": False,
        }
        state = self.make_state(entry)
        commit = self.committer(state)
        tag_key = self.tag_key("notes", SIDS["second"])
        self.set_restic_plan(
            {
                "check": {"code": 0},
                tag_key: {"code": 11, "stderr": "repository is already locked"},
            }
        )
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "check", [SIDS["second"]], state, commit)
        self.assertEqual(caught.exception.code, 75)
        updated = state["sources"]["notes"]
        self.assertIs(updated["check_ok"], False)
        self.assertEqual(updated["staged_snapshot"], SIDS["second"])
        self.assertNotIn("good_snapshot", updated)
        self.assertEqual(self.commits[-1], state)
        self.assertEqual(len(self.restic_calls()), 2)

    def test_check_id_tag_without_new_id_marks_failed(self):
        entry = {
            "save_ok": True,
            "read_ok": True,
            "snapshot": SIDS["second"],
            "staged_snapshot": SIDS["second"],
            "check_ok": False,
        }
        state = self.make_state(entry)
        commit = self.committer(state)
        tag_key = self.tag_key("notes", SIDS["second"])
        self.set_restic_plan(
            {
                "check": {"code": 0},
                tag_key: {
                    "code": 0,
                    "stdout": json.dumps({"message_type": "summary", "changed_snapshots": 0}) + "\n",
                },
            }
        )
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "check", [SIDS["second"]], state, commit)
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("no new snapshot id", caught.exception.detail)
        updated = state["sources"]["notes"]
        self.assertIs(updated["check_ok"], False)
        self.assertEqual(updated["staged_snapshot"], SIDS["second"])
        self.assertNotIn("good_snapshot", updated)
        self.assertEqual(self.commits[-1], state)

    def test_check_id_failed_repo_check_only_invalidates_target(self):
        notes = {
            "save_ok": True,
            "read_ok": True,
            "snapshot": SIDS["first"],
            "staged_snapshot": SIDS["first"],
            "check_ok": True,
            "marker": 1,
        }
        photos = dict(
            PROMOTED,
            check_ok=True,
            marker=2,
            snapshot=SIDS["second"],
            good_snapshot=SIDS["second"],
        )
        state = self.make_state(notes, photos)
        commit = self.committer(state)
        self.set_restic_plan({"check": {"code": 1, "stderr": "Fatal: pack file is damaged"}})
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "check", [SIDS["first"]], state, commit)
        self.assertEqual(caught.exception.code, 1)
        self.assertIs(state["sources"]["notes"]["check_ok"], False)
        self.assertIs(state["sources"]["photos"]["check_ok"], True)
        self.assertEqual(state["sources"]["notes"]["marker"], 1)
        self.assertEqual(state["sources"]["photos"]["marker"], 2)
        self.assertEqual(self.commits[-1], state)
        self.assertEqual([call["args"] for call in self.restic_calls()], [CHECK_ARGS])

    def test_check_rejects_non_hex_id(self):
        state = self.make_state()
        commit = self.committer(state)
        for target in ("--help", "latest", "LATEST", "../path", "xyz"):
            with self.subTest(target=target):
                with self.assertRaises(Error) as caught:
                    storage.execute(self.cfg, "check", [target], state, commit)
                self.assertEqual(caught.exception.code, 64)
        self.assertEqual(self.restic_calls(), [])

    def test_forget_refuses_every_unpromoted_state(self):
        for case in SPEC["forget_refusals"]:
            with self.subTest(case=case["name"]):
                self.clear_calls()
                state = self.make_state(copy.deepcopy(case["entry"]))
                before = copy.deepcopy(state)
                commit = self.committer(state)
                self.set_restic_plan({"forget": {"code": 0}})
                with self.assertRaises(Error) as caught:
                    storage.execute(self.cfg, "forget", ["notes"], state, commit)
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("refusing to forget snapshots for notes", caught.exception.detail)
                self.assertEqual(state, before)
                self.assertEqual(self.commits, [])
                self.assertEqual(self.restic_calls(), [])

    def test_forget_unknown_source(self):
        state = self.make_state(dict(PROMOTED))
        before = copy.deepcopy(state)
        commit = self.committer(state)
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "forget", ["ghost"], state, commit)
        self.assertEqual(caught.exception.code, 78)
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])
        self.assertEqual(self.restic_calls(), [])

    def test_forget_success_uses_default_retention(self):
        entry = dict(PROMOTED, restore_at="2026-12-02T00:00:00Z", marker=8)
        state = self.make_state(entry)
        commit = self.committer(state)
        self.set_restic_plan({"forget": {"code": 0}})
        result = storage.execute(self.cfg, "forget", ["notes"], state, commit)
        retention = SPEC["retention_default"]
        self.assertEqual(result["command"], "forget")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["source"], "notes")
        self.assertEqual(result["retention"], retention)
        self.assertTrue(result["forget_at"].endswith("Z"))
        self.assertEqual(state["sources"]["notes"]["forget_at"], result["forget_at"])
        self.assertEqual(state["sources"]["notes"]["marker"], 8)
        self.assertEqual(state["sources"]["notes"]["restore_at"], "2026-12-02T00:00:00Z")
        for key in ("save_ok", "read_ok", "check_ok", "snapshot", "good_snapshot", "good_at"):
            self.assertEqual(state["sources"]["notes"][key], PROMOTED[key])
        self.assertEqual(state["failures"]["old:notes"]["id"], "old:notes")
        self.assertEqual(state["extra"], "keep")
        self.assertEqual(self.commits[-1], state)
        calls = self.restic_calls()
        self.assertEqual(
            calls[0]["args"],
            [
                "forget",
                "--tag",
                "good:notes",
                "--keep-last",
                "1",
                "--keep-daily",
                str(retention["daily"]),
                "--keep-weekly",
                str(retention["weekly"]),
                "--keep-monthly",
                str(retention["monthly"]),
                "--prune",
            ],
        )
        self.assertEqual(
            calls[0]["env"],
            {
                "RESTIC_PASSWORD_FILE": self.cfg["password_file"],
                "RESTIC_REPOSITORY": self.cfg["repo"],
            },
        )

    def test_forget_success_uses_configured_retention(self):
        data = copy.deepcopy(BASE_CONFIG)
        data["repo"] = str(self.dir / "repository")
        data["password_file"] = str(self.password)
        data["sources"] = [{"name": "notes", "path": str(self.dir / "input")}]
        data["retention"] = {"daily": 3, "weekly": 2, "monthly": 1}
        cfg = self.load_config(data)
        state = self.make_state(dict(PROMOTED))
        commit = self.committer(state)
        self.set_restic_plan({"forget": {"code": 0}})
        result = storage.execute(cfg, "forget", ["notes"], state, commit)
        self.assertEqual(result["retention"], {"daily": 3, "weekly": 2, "monthly": 1})
        args = self.restic_calls()[0]["args"]
        self.assertEqual(args[args.index("--keep-daily") + 1], "3")
        self.assertEqual(args[args.index("--keep-weekly") + 1], "2")
        self.assertEqual(args[args.index("--keep-monthly") + 1], "1")

    def test_forget_restic_failure_leaves_state(self):
        state = self.make_state(dict(PROMOTED))
        before = copy.deepcopy(state)
        commit = self.committer(state)
        self.set_restic_plan(
            {
                "forget": {
                    "code": 1,
                    "stderr": "ssh: connect to host backup.example.com port 22: Connection refused",
                }
            }
        )
        with self.assertRaises(Error) as caught:
            storage.execute(self.cfg, "forget", ["notes"], state, commit)
        self.assertEqual(caught.exception.code, 69)
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])
        self.assertEqual(len(self.restic_calls()), 1)

    def test_restore_explicit_id_extracts_and_records(self):
        dump = self.write_dump({"top.txt": "top content\n", "dir/inner.txt": "inner content\n"})
        self.set_restic_plan({"dump": {"code": 0, "dump_file": dump}})
        target = self.dir / "restore-target"
        state = self.make_state({"good_at": "2026-12-01T00:00:00Z", "marker": "keep"})
        commit = self.committer(state)
        result = storage.execute(
            self.cfg, "restore", ["notes", "abc123def456", ".", str(target)], state, commit
        )
        self.assertEqual(result["command"], "restore")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["source"], "notes")
        self.assertEqual(result["snapshot"], "abc123def456")
        self.assertEqual(result["path"], ".")
        self.assertEqual(result["target"], str(target))
        self.assertTrue(result["restore_at"].endswith("Z"))
        self.assertEqual((target / "top.txt").read_text(encoding="utf-8"), "top content\n")
        self.assertEqual((target / "dir" / "inner.txt").read_text(encoding="utf-8"), "inner content\n")
        entry = state["sources"]["notes"]
        self.assertEqual(entry["restore_at"], result["restore_at"])
        self.assertEqual(entry["good_at"], "2026-12-01T00:00:00Z")
        self.assertEqual(entry["marker"], "keep")
        self.assertEqual(state["failures"]["old:notes"]["id"], "old:notes")
        self.assertEqual(state["extra"], "keep")
        self.assertEqual(self.commits[-1], state)
        calls = self.restic_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0]["args"],
            ["dump", "abc123def456", ARCHIVE["dump_path"].format(name="notes")],
        )
        self.assertEqual(
            calls[0]["env"],
            {
                "RESTIC_PASSWORD_FILE": self.cfg["password_file"],
                "RESTIC_REPOSITORY": self.cfg["repo"],
            },
        )

    def test_restore_selected_path_only(self):
        dump = self.write_dump({"top.txt": "top\n", "dir/inner.txt": "inner\n"})
        self.set_restic_plan({"dump": {"code": 0, "dump_file": dump}})
        target = self.dir / "restore-subpath"
        state = self.make_state()
        commit = self.committer(state)
        result = storage.execute(
            self.cfg,
            "restore",
            ["notes", SIDS["first"], "dir/inner.txt", str(target)],
            state,
            commit,
        )
        self.assertEqual(result["path"], "dir/inner.txt")
        self.assertEqual((target / "dir" / "inner.txt").read_text(encoding="utf-8"), "inner\n")
        self.assertFalse((target / "top.txt").exists())

    def test_restore_latest_picks_newest_good_snapshot(self):
        dump = self.write_dump({"notes.txt": "latest\n"})
        snapshots = json.dumps(SPEC["latest_snapshots"])
        self.set_restic_plan(
            {
                "snapshots": {"code": 0, "stdout": snapshots},
                "dump": {"code": 0, "dump_file": dump},
            }
        )
        target = self.dir / "restore-latest"
        state = self.make_state()
        commit = self.committer(state)
        result = storage.execute(
            self.cfg, "restore", ["notes", "latest", ".", str(target)], state, commit
        )
        self.assertEqual(result["snapshot"], SPEC["latest_expected"])
        self.assertEqual((target / "notes.txt").read_text(encoding="utf-8"), "latest\n")
        calls = self.restic_calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["args"], ["snapshots", "--json", "--tag", "good:notes"])
        self.assertEqual(
            calls[1]["args"],
            ["dump", SPEC["latest_expected"], ARCHIVE["dump_path"].format(name="notes")],
        )
        self.assertEqual(state["sources"]["notes"]["restore_at"], result["restore_at"])
        self.assertEqual(state["failures"]["old:notes"]["id"], "old:notes")
        self.assertEqual(self.commits[-1], state)

    def test_restore_latest_errors_and_latest_snapshot_id_validation(self):
        self.set_restic_plan({"snapshots": {"code": 0, "stdout": "[]"}})
        state = self.make_state({"marker": 1})
        before = copy.deepcopy(state)
        commit = self.committer(state)
        with self.assertRaises(Error) as caught:
            storage.execute(
                self.cfg,
                "restore",
                ["notes", "latest", ".", str(self.dir / "target-a")],
                state,
                commit,
            )
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("no good snapshot", caught.exception.detail)
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])
        self.assertEqual(len(self.restic_calls()), 1)

        self.clear_calls()
        bad_id_list = [{"id": "--tag", "time": "2026-12-25T00:00:00Z"}]
        self.set_restic_plan({"snapshots": {"code": 0, "stdout": json.dumps(bad_id_list)}})
        with self.assertRaises(Error) as caught:
            storage.execute(
                self.cfg,
                "restore",
                ["notes", "latest", ".", str(self.dir / "target-b")],
                state,
                commit,
            )
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(self.restic_calls()[-1]["args"][0], "snapshots")

        self.clear_calls()
        self.set_restic_plan(
            {
                "snapshots": {
                    "code": 1,
                    "stderr": "ssh: connect to host backup.example.com port 22: Connection refused",
                }
            }
        )
        with self.assertRaises(Error) as caught:
            storage.execute(
                self.cfg,
                "restore",
                ["notes", "latest", ".", str(self.dir / "target-c")],
                state,
                commit,
            )
        self.assertEqual(caught.exception.code, 69)
        self.assertIn("could not be reached", caught.exception.detail)
        self.assertNotIn("backup.example.com", caught.exception.detail)
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])

        self.clear_calls()
        self.set_restic_plan({"snapshots": {"code": 0, "stdout": "not json"}})
        with self.assertRaises(Error) as caught:
            storage.execute(
                self.cfg,
                "restore",
                ["notes", "latest", ".", str(self.dir / "target-d")],
                state,
                commit,
            )
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("invalid JSON", caught.exception.detail)
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])

    def test_restore_refuses_nonempty_target_and_stops_dump(self):
        dump = self.write_dump({"top.txt": "new\n"})
        self.set_restic_plan({"dump": {"code": 0, "dump_file": dump, "sleep": 10}})
        target = self.dir / "restore-nonempty"
        target.mkdir()
        keeper = target / "keep.txt"
        keeper.write_text("old\n", encoding="utf-8")
        state = self.make_state({"restore_at": "2026-12-01T00:00:00Z", "marker": 3})
        before = copy.deepcopy(state)
        commit = self.committer(state)
        started = time.monotonic()
        with self.assertRaises(Error) as caught:
            storage.execute(
                self.cfg, "restore", ["notes", SIDS["first"], ".", str(target)], state, commit
            )
        elapsed = time.monotonic() - started
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("not empty", caught.exception.detail)
        self.assertNotIn(str(target), caught.exception.detail)
        self.assertLess(elapsed, 2)
        self.assertEqual(keeper.read_text(encoding="utf-8"), "old\n")
        self.assertEqual(sorted(path.name for path in target.iterdir()), ["keep.txt"])
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])

    def test_restore_dump_failures_and_bad_path(self):
        state = self.make_state({"restore_at": "2026-12-01T00:00:00Z", "marker": 3})
        before = copy.deepcopy(state)
        commit = self.committer(state)
        self.set_restic_plan(
            {
                "dump": {
                    "code": 1,
                    "stderr": "ssh: connect to host backup.example.com port 22: Connection refused",
                }
            }
        )
        with self.assertRaises(Error) as caught:
            storage.execute(
                self.cfg,
                "restore",
                ["notes", SIDS["first"], ".", str(self.dir / "target-d")],
                state,
                commit,
            )
        self.assertEqual(caught.exception.code, 69)
        self.assertIn("restoring notes failed", caught.exception.detail)
        self.assertIn("could not be reached", caught.exception.detail)
        self.assertNotIn("backup.example.com", caught.exception.detail)
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])

        self.clear_calls()
        self.set_restic_plan({"dump": {"code": 10, "stderr": "Fatal: repository does not exist"}})
        with self.assertRaises(Error) as caught:
            storage.execute(
                self.cfg,
                "restore",
                ["notes", SIDS["first"], ".", str(self.dir / "target-e")],
                state,
                commit,
            )
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("repository does not exist", caught.exception.detail)
        self.assertEqual(state, before)

        self.clear_calls()
        dump = self.write_dump({"top.txt": "top\n"})
        self.set_restic_plan({"dump": {"code": 0, "dump_file": dump}})
        with self.assertRaises(Error) as caught:
            storage.execute(
                self.cfg,
                "restore",
                ["notes", SIDS["first"], "missing.txt", str(self.dir / "target-f")],
                state,
                commit,
            )
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("could not be restored", caught.exception.detail)
        self.assertNotIn("missing.txt", caught.exception.detail)
        self.assertNotIn(str(self.dir / "target-f"), caught.exception.detail)
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])

        self.clear_calls()
        bad = self.dir / "bad.tar"
        bad.write_bytes(b"not a tar archive")
        self.set_restic_plan({"dump": {"code": 0, "dump_file": str(bad)}})
        with self.assertRaises(Error) as caught:
            storage.execute(
                self.cfg,
                "restore",
                ["notes", SIDS["first"], ".", str(self.dir / "target-g")],
                state,
                commit,
            )
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])

    def test_restore_unknown_source_and_missing_restic(self):
        state = self.make_state()
        before = copy.deepcopy(state)
        commit = self.committer(state)
        target = self.dir / "restore-unknown"
        with self.assertRaises(Error) as caught:
            storage.execute(
                self.cfg, "restore", ["ghost", SIDS["first"], ".", str(target)], state, commit
            )
        self.assertEqual(caught.exception.code, 78)
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])
        self.assertEqual(self.restic_calls(), [])

        empty_bin = self.dir / "empty-bin"
        empty_bin.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty_bin)}):
            with self.assertRaises(Error) as caught:
                storage.execute(
                    self.cfg,
                    "restore",
                    ["notes", SIDS["first"], ".", str(target)],
                    state,
                    commit,
                )
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("restic is not installed", caught.exception.detail)
        self.assertFalse(target.exists())
        self.assertEqual(state, before)
        self.assertEqual(self.commits, [])

    def test_restore_rejects_non_hex_or_other_latest_spellings(self):
        state = self.make_state()
        commit = self.committer(state)
        for selector in ("--help", "LATEST", "Latest", "latest ", "../x", "xyz"):
            with self.subTest(selector=selector):
                with self.assertRaises(Error) as caught:
                    storage.execute(
                        self.cfg,
                        "restore",
                        ["notes", selector, ".", str(self.dir / "target-bad")],
                        state,
                        commit,
                    )
                self.assertEqual(caught.exception.code, 64)
        self.assertEqual(self.restic_calls(), [])
        self.assertEqual(self.commits, [])

    def test_bad_argument_counts(self):
        state = self.make_state()
        commit = self.committer(state)
        for command, args in (
            ("init", ["extra"]),
            ("unlock", ["extra"]),
            ("save", []),
            ("check", []),
            ("forget", []),
            ("restore", ["notes", SIDS["first"], "."]),
        ):
            with self.subTest(command=command):
                with self.assertRaises(Error) as caught:
                    storage.execute(self.cfg, command, args, state, commit)
                self.assertEqual(caught.exception.code, 64)


if __name__ == "__main__":
    unittest.main()
