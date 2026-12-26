import copy
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import Error
import settings

SPEC = json.loads((ROOT / "spec" / "settings.json").read_text(encoding="utf-8"))

BASE_CONFIG = {
    "repo": "repository",
    "password_file": "private/password",
    "sources": [{"name": "notes", "path": "input"}],
}


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.config = self.dir / "config.yml"

    def abs(self, *parts):
        return os.path.abspath(os.path.join(str(self.dir), *parts))

    def write_config(self, data):
        self.config.write_text(json.dumps(data), encoding="utf-8")
        return self.config

    def load_config(self, data):
        self.write_config(data)
        return settings.load(str(self.config))

    def make_cfg(self, **overrides):
        data = copy.deepcopy(BASE_CONFIG)
        data.update(overrides)
        return self.load_config(data)

    def private_dir(self, relative="private"):
        current = self.dir
        for part in Path(relative).parts:
            current = current / part
            if not current.exists():
                current.mkdir(mode=0o700)
                os.chmod(current, 0o700)
        return current

    def write_secret_file(self, relative, content):
        path = self.dir / relative
        self.private_dir(str(Path(relative).parent))
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def write_secret(self, relative="private/password", content="example-password\n"):
        return self.write_secret_file(relative, content)

    def assert_load_error(self, data, needle=None):
        self.write_config(data)
        with self.assertRaises(Error) as caught:
            settings.load(str(self.config))
        error = caught.exception
        self.assertEqual(error.code, 78)
        if needle is not None:
            self.assertIn(needle, error.detail)
        return error

    def test_defaults_and_path_resolution(self):
        cfg = self.load_config(BASE_CONFIG)
        self.assertEqual(cfg["_config"], self.abs("config.yml"))
        self.assertEqual(cfg["repo"], self.abs("repository"))
        self.assertEqual(cfg["password_file"], self.abs("private", "password"))
        self.assertIsNone(cfg["repo_env"])
        self.assertIsNone(cfg["wake_cmd"])
        self.assertIsNone(cfg["wake_address"])
        self.assertEqual(cfg["wake_limit"], 120)
        self.assertIsNone(cfg["sleep_cmd"])
        self.assertEqual(cfg["late_after"], 172800)
        self.assertEqual(cfg["status_file"], os.path.abspath("/Users/Shared/underground-status/backup.json"))
        self.assertEqual(cfg["data_dir"], os.path.abspath(os.path.expanduser("~/.local/share/backup")))
        self.assertIsNone(cfg["alert"])
        self.assertEqual(cfg["log_days"], 30)
        self.assertEqual(cfg["retention"], {"daily": 14, "weekly": 8, "monthly": 12})
        self.assertEqual(
            cfg["sources"],
            {"notes": {"name": "notes", "path": self.abs("input"), "sqlite": [], "exclude": []}},
        )
        self.assertFalse((self.dir / "input").exists())
        self.assertFalse((self.dir / "private").exists())
        self.assertFalse((self.dir / "repository").exists())

    def test_relative_config_path(self):
        self.write_config(BASE_CONFIG)
        relative = os.path.relpath(str(self.config), os.getcwd())
        cfg = settings.load(relative)
        self.assertEqual(cfg["_config"], self.abs("config.yml"))

    def test_relative_paths_are_normalized(self):
        data = copy.deepcopy(BASE_CONFIG)
        data["repo"] = "./repository/../repository"
        data["password_file"] = "private/../private/password"
        data["sources"] = [{"name": "notes", "path": "./input"}]
        cfg = self.load_config(data)
        self.assertEqual(cfg["repo"], self.abs("repository"))
        self.assertEqual(cfg["password_file"], self.abs("private", "password"))
        self.assertEqual(cfg["sources"]["notes"]["path"], self.abs("input"))

    def test_commands_and_wake_fields(self):
        data = copy.deepcopy(BASE_CONFIG)
        data.update({
            "wake_cmd": ["wake-helper", "192.0.2.10", "192.0.2.255"],
            "wake_address": "192.0.2.10:22",
            "wake_limit": "2m",
            "sleep_cmd": ["sleep-helper", "192.0.2.10"],
            "alert": ["notify", "--json"],
        })
        cfg = self.load_config(data)
        self.assertEqual(cfg["wake_cmd"], ["wake-helper", "192.0.2.10", "192.0.2.255"])
        self.assertEqual(cfg["wake_address"], "192.0.2.10:22")
        self.assertEqual(cfg["wake_limit"], 120)
        self.assertEqual(cfg["sleep_cmd"], ["sleep-helper", "192.0.2.10"])
        self.assertEqual(cfg["alert"], ["notify", "--json"])

    def test_optional_nulls_are_unset(self):
        data = copy.deepcopy(BASE_CONFIG)
        data.update({"repo_env": None, "wake_cmd": None, "wake_address": None, "sleep_cmd": None, "alert": None})
        cfg = self.load_config(data)
        for key in ("repo_env", "wake_cmd", "wake_address", "sleep_cmd", "alert"):
            self.assertIsNone(cfg[key])

    def test_source_cmd_and_lists(self):
        data = copy.deepcopy(BASE_CONFIG)
        data["sources"] = [
            {"name": "home", "path": "input", "sqlite": ["state/app.db"], "exclude": ["*.tmp", "cache/"]},
            {"name": "remote", "source_cmd": ["collect", "--role", "agent"], "sqlite": [], "exclude": ["logs/"]},
        ]
        cfg = self.load_config(data)
        self.assertEqual(list(cfg["sources"]), ["home", "remote"])
        home = cfg["sources"]["home"]
        self.assertEqual(home["path"], self.abs("input"))
        self.assertEqual(home["sqlite"], ["state/app.db"])
        self.assertEqual(home["exclude"], ["*.tmp", "cache/"])
        remote = cfg["sources"]["remote"]
        self.assertNotIn("path", remote)
        self.assertEqual(remote["source_cmd"], ["collect", "--role", "agent"])
        self.assertEqual(remote["sqlite"], [])
        self.assertEqual(remote["exclude"], ["logs/"])

    def test_repo_urls_and_local_prefix(self):
        cases = [
            ("sftp:backup.example.com:/srv/backup", "sftp:backup.example.com:/srv/backup"),
            ("s3:s3.example.com/bucket", "s3:s3.example.com/bucket"),
            ("rest:https://backup.example.com/repo", "rest:https://backup.example.com/repo"),
            ("local:repository", self.abs("repository")),
            ("local:/srv/backup", "/srv/backup"),
        ]
        for repo, expected in cases:
            with self.subTest(repo=repo):
                data = copy.deepcopy(BASE_CONFIG)
                data["repo"] = repo
                cfg = self.load_config(data)
                self.assertEqual(cfg["repo"], expected)

    def test_durations_from_spec(self):
        for case in SPEC["durations"]:
            with self.subTest(case=case):
                data = copy.deepcopy(BASE_CONFIG)
                data[case["field"]] = case["value"]
                cfg = self.load_config(data)
                self.assertEqual(cfg[case["field"]], case["seconds"])

    def test_invalid_durations_from_spec(self):
        for case in SPEC["invalid_durations"]:
            with self.subTest(case=case):
                data = copy.deepcopy(BASE_CONFIG)
                data[case["field"]] = case["value"]
                self.assert_load_error(data, case["field"])

    def test_wake_addresses_from_spec(self):
        for address in SPEC["valid_addresses"]:
            with self.subTest(address=address):
                cfg = self.make_cfg(wake_address=address)
                self.assertEqual(cfg["wake_address"], address)
        for address in SPEC["invalid_addresses"]:
            with self.subTest(address=address):
                error = self.assert_load_error(dict(copy.deepcopy(BASE_CONFIG), wake_address=address), "wake_address")
                self.assertEqual(error.code, 78)

    def test_invalid_configs_from_spec(self):
        for case in SPEC["invalid_configs"]:
            with self.subTest(case=case["name"]):
                if "raw" in case:
                    self.config.write_text(case["raw"], encoding="utf-8")
                else:
                    data = copy.deepcopy(BASE_CONFIG)
                    for key in case.get("remove", []):
                        data.pop(key, None)
                    data.update(copy.deepcopy(case.get("set", {})))
                    self.write_config(data)
                with self.assertRaises(Error) as caught:
                    settings.load(str(self.config))
                error = caught.exception
                self.assertEqual(error.code, 78)
                if case.get("field"):
                    self.assertIn(case["field"], error.detail)
                if case.get("secret"):
                    self.assertNotIn(case["secret"], error.detail)
                    self.assertNotIn(case["secret"], error.action)

    def test_missing_directory_and_empty_config_path(self):
        with self.assertRaises(Error) as caught:
            settings.load(str(self.dir / "nope.yml"))
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("missing", caught.exception.detail)
        with self.assertRaises(Error) as caught:
            settings.load(str(self.dir))
        self.assertEqual(caught.exception.code, 78)
        with self.assertRaises(Error) as caught:
            settings.load("")
        self.assertEqual(caught.exception.code, 78)

    def test_non_utf8_config(self):
        self.config.write_bytes(b"\xff\xfe{")
        with self.assertRaises(Error) as caught:
            settings.load(str(self.config))
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("UTF-8", caught.exception.detail)

    def test_load_checks_no_secrets_or_sources(self):
        data = {
            "repo": "repository",
            "password_file": "missing/password",
            "repo_env": "missing/repo.env",
            "sources": [
                {"name": "notes", "path": "missing-input"},
                {"name": "remote", "source_cmd": ["missing-tool", "arg"]},
            ],
            "status_file": "missing-published/backup.json",
            "data_dir": "missing-state",
        }
        cfg = self.load_config(data)
        self.assertEqual(cfg["repo_env"], self.abs("missing", "repo.env"))
        self.assertEqual(cfg["sources"]["notes"]["path"], self.abs("missing-input"))
        self.assertEqual(cfg["sources"]["remote"]["source_cmd"], ["missing-tool", "arg"])
        self.assertFalse((self.dir / "missing").exists())
        self.assertFalse((self.dir / "missing-input").exists())

    def test_example_config(self):
        path = ROOT / "example-config.yml"
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(raw, SPEC["example"])
        cfg = settings.load(str(path))
        base = os.path.dirname(os.path.abspath(str(path)))
        self.assertEqual(cfg["_config"], os.path.abspath(str(path)))
        self.assertEqual(cfg["repo"], os.path.join(base, "repository"))
        self.assertEqual(cfg["password_file"], os.path.join(base, "private", "password"))
        self.assertEqual(list(cfg["sources"]), ["notes"])
        self.assertEqual(cfg["sources"]["notes"]["path"], os.path.join(base, "input"))
        self.assertEqual(cfg["data_dir"], os.path.join(base, "state"))
        self.assertEqual(cfg["status_file"], os.path.join(base, "published", "backup.json"))
        self.assertEqual(cfg["retention"], {"daily": 14, "weekly": 8, "monthly": 12})
        self.assertEqual(cfg["late_after"], 172800)
        self.assertEqual(cfg["wake_limit"], 120)
        self.assertEqual(cfg["log_days"], 30)

    def test_credentials_env_literal_and_safe(self):
        pw = self.write_secret()
        marker = self.abs("never-created")
        lines = ["# provider credentials", ""]
        for key, value in SPEC["repo_env_ok"].items():
            lines.append(f"{key}={value}")
        lines.append(f"EXAMPLE_COMMAND=$(touch {marker})`touch {marker}`")
        self.write_secret_file("private/repo.env", "\n".join(lines) + "\n")
        before = dict(os.environ)
        cfg = self.make_cfg(repo="s3:s3.example.com/bucket", repo_env="private/repo.env")
        env = settings.credentials(cfg)
        self.assertEqual(env["RESTIC_REPOSITORY"], "s3:s3.example.com/bucket")
        self.assertEqual(env["RESTIC_PASSWORD_FILE"], str(pw))
        for key, value in SPEC["repo_env_ok"].items():
            expected = value[1:-1] if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"" else value
            self.assertEqual(env[key], expected)
        self.assertEqual(env["EXAMPLE_COMMAND"], f"$(touch {marker})`touch {marker}`")
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(dict(os.environ), before)

    def test_credentials_without_repo_env(self):
        pw = self.write_secret()
        env = settings.credentials(self.make_cfg())
        self.assertEqual(env, {"RESTIC_REPOSITORY": self.abs("repository"), "RESTIC_PASSWORD_FILE": str(pw)})

    def test_credentials_missing_password(self):
        cfg = self.make_cfg()
        with self.assertRaises(Error) as caught:
            settings.credentials(cfg)
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("password file", caught.exception.detail)
        self.assertIn("missing", caught.exception.detail)
        self.assertNotIn(str(self.dir), caught.exception.detail)
        self.assertNotIn(str(self.dir), caught.exception.action)

    def test_credentials_empty_password(self):
        self.write_secret(content=" \n\t\n")
        with self.assertRaises(Error) as caught:
            settings.credentials(self.make_cfg())
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("empty", caught.exception.detail)

    def test_credentials_password_not_regular_file(self):
        (self.private_dir() / "password").mkdir(mode=0o700)
        with self.assertRaises(Error) as caught:
            settings.credentials(self.make_cfg())
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("regular file", caught.exception.detail)

    def test_credentials_error_does_not_echo_secret(self):
        secret = "example-password-value-123"
        self.write_secret(content=secret + "\n")
        self.write_secret_file("private/repo.env", "PATH=/tmp/example-value\n")
        cfg = self.make_cfg(repo_env="private/repo.env")
        with self.assertRaises(Error) as caught:
            settings.credentials(cfg)
        error = caught.exception
        self.assertEqual(error.code, 78)
        self.assertIn("PATH", error.detail)
        self.assertNotIn(secret, error.detail)
        self.assertNotIn(secret, error.action)
        self.assertNotIn("/tmp/example-value", error.detail)
        self.assertNotIn("/tmp/example-value", error.action)

    def test_credentials_missing_and_bad_repo_env(self):
        self.write_secret()
        cfg = self.make_cfg(repo_env="private/repo.env")
        with self.assertRaises(Error) as caught:
            settings.credentials(cfg)
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("repo_env", caught.exception.detail)
        self.assertNotIn(str(self.dir), caught.exception.detail)
        self.assertNotIn(str(self.dir), caught.exception.action)
        (self.private_dir() / "repo.env").mkdir(mode=0o700)
        with self.assertRaises(Error) as caught:
            settings.credentials(cfg)
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("repo_env", caught.exception.detail)
        (self.dir / "private" / "repo.env").rmdir()
        self.write_secret_file("private/repo.env", b"EXAMPLE_KEY=\xff\xfe\n")
        with self.assertRaises(Error) as caught:
            settings.credentials(cfg)
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("repo_env", caught.exception.detail)

    def test_credentials_dangerous_repo_env_from_spec(self):
        self.write_secret()
        secret_value = "example-secret-not-echoed"
        for key in SPEC["dangerous_repo_env"]:
            with self.subTest(key=key):
                self.write_secret_file("private/repo.env", f"{key}={secret_value}\n")
                cfg = self.make_cfg(repo_env="private/repo.env")
                with self.assertRaises(Error) as caught:
                    settings.credentials(cfg)
                error = caught.exception
                self.assertEqual(error.code, 78)
                self.assertIn(key, error.detail)
                self.assertNotIn(secret_value, error.detail)
                self.assertNotIn(secret_value, error.action)

    def test_credentials_bad_repo_env_lines_from_spec(self):
        self.write_secret()
        for case in SPEC["repo_env_bad_lines"]:
            with self.subTest(case=case["name"]):
                self.write_secret_file("private/repo.env", case["text"])
                cfg = self.make_cfg(repo_env="private/repo.env")
                with self.assertRaises(Error) as caught:
                    settings.credentials(cfg)
                error = caught.exception
                self.assertEqual(error.code, 78)
                if case.get("mentions"):
                    self.assertIn(case["mentions"], error.detail)
                if case.get("secret"):
                    self.assertNotIn(case["secret"], error.detail)
                    self.assertNotIn(case["secret"], error.action)

    def test_repo_state_public(self):
        self.write_config(BASE_CONFIG)
        self.assertEqual(settings.repo_state(self.abs("repository")), "new")
        (self.dir / "repository").mkdir()
        self.assertEqual(settings.repo_state(self.abs("repository")), "empty")
        (self.dir / "repository" / "file").write_text("x", encoding="utf-8")
        self.assertEqual(settings.repo_state(self.abs("repository")), "existing")
        self.assertEqual(settings.repo_state(self.abs("config.yml")), "existing")
        self.assertEqual(settings.repo_state(self.abs("missing-config.yml")), "new")
        self.assertEqual(settings.repo_state("sftp:backup.example.com:/srv/backup"), "remote")
        self.assertEqual(settings.repo_state("local:" + self.abs("repository")), "existing")
        with self.assertRaises(Error) as caught:
            settings.repo_state("")
        self.assertEqual(caught.exception.code, 78)

    def test_setup_creates_password_for_new_local_repo(self):
        cfg = self.make_cfg()
        result = settings.setup(cfg)
        pw = self.dir / "private" / "password"
        self.assertTrue(result["created_password"])
        self.assertEqual(result["repo_state"], "new")
        self.assertEqual(set(result), {"created_password", "repo_state", "time"})
        self.assertTrue(result["time"].endswith("Z"))
        self.assertTrue(pw.is_file())
        content = pw.read_text(encoding="utf-8")
        self.assertTrue(content.strip())
        self.assertNotIn(content.strip(), json.dumps(result))
        self.assertEqual(stat.S_IMODE(pw.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(pw.parent.stat().st_mode), 0o700)
        again = settings.setup(cfg)
        self.assertFalse(again["created_password"])
        self.assertEqual(again["repo_state"], "new")
        self.assertEqual(pw.read_text(encoding="utf-8"), content)

    def test_setup_creates_password_for_empty_local_repo_dir(self):
        (self.dir / "repository").mkdir()
        result = settings.setup(self.make_cfg())
        self.assertTrue(result["created_password"])
        self.assertEqual(result["repo_state"], "empty")
        self.assertEqual(stat.S_IMODE((self.dir / "private" / "password").stat().st_mode), 0o600)

    def test_setup_refuses_nonempty_repo(self):
        repo = self.dir / "repository"
        repo.mkdir()
        (repo / "existing").write_text("x", encoding="utf-8")
        with self.assertRaises(Error) as caught:
            settings.setup(self.make_cfg())
        self.assertEqual(caught.exception.code, 2)
        self.assertFalse((self.dir / "private").exists())

    def test_setup_refuses_repo_file(self):
        (self.dir / "repository").write_text("not a folder", encoding="utf-8")
        with self.assertRaises(Error) as caught:
            settings.setup(self.make_cfg())
        self.assertEqual(caught.exception.code, 2)
        self.assertFalse((self.dir / "private").exists())

    def test_setup_refuses_remote_repo(self):
        cfg = self.make_cfg(repo="sftp:backup.example.com:/srv/backup")
        with self.assertRaises(Error) as caught:
            settings.setup(cfg)
        self.assertEqual(caught.exception.code, 2)
        self.assertFalse((self.dir / "private").exists())

    def test_setup_keeps_existing_password(self):
        pw = self.write_secret(content="example-existing-password\n")
        (self.dir / "repository").mkdir()
        result = settings.setup(self.make_cfg())
        self.assertFalse(result["created_password"])
        self.assertEqual(result["repo_state"], "empty")
        self.assertEqual(pw.read_text(encoding="utf-8"), "example-existing-password\n")
        self.assertNotIn("example-existing-password", json.dumps(result))

    def test_setup_existing_password_with_nonempty_repo(self):
        repo = self.dir / "repository"
        repo.mkdir()
        (repo / "existing").write_text("x", encoding="utf-8")
        self.write_secret()
        result = settings.setup(self.make_cfg())
        self.assertFalse(result["created_password"])
        self.assertEqual(result["repo_state"], "existing")

    def test_setup_refuses_existing_empty_password(self):
        pw = self.write_secret(content="")
        with self.assertRaises(Error) as caught:
            settings.setup(self.make_cfg())
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(pw.read_text(encoding="utf-8"), "")

    def test_setup_password_path_is_folder(self):
        (self.private_dir() / "password").mkdir(mode=0o700)
        with self.assertRaises(Error) as caught:
            settings.setup(self.make_cfg())
        self.assertEqual(caught.exception.code, 78)

    def test_setup_refuses_dangling_password_symlink(self):
        private = self.private_dir()
        target = self.dir / "secret-target"
        (private / "password").symlink_to(target)
        with self.assertRaises(Error) as caught:
            settings.setup(self.make_cfg())
        self.assertEqual(caught.exception.code, 78)
        self.assertFalse(target.exists())

    def test_setup_cannot_create_password_folder(self):
        (self.dir / "private").write_text("file", encoding="utf-8")
        with self.assertRaises(Error) as caught:
            settings.setup(self.make_cfg())
        self.assertEqual(caught.exception.code, 77)
        self.assertEqual((self.dir / "private").read_text(encoding="utf-8"), "file")

    def test_setup_result_has_no_paths_or_secrets(self):
        result = settings.setup(self.make_cfg())
        dumped = json.dumps(result)
        self.assertNotIn(str(self.dir), dumped)
        content = (self.dir / "private" / "password").read_text(encoding="utf-8").strip()
        self.assertNotIn(content, dumped)

    def test_setup_creates_private_nested_folders(self):
        data = copy.deepcopy(BASE_CONFIG)
        data["password_file"] = "private/nested/password"
        cfg = self.load_config(data)
        result = settings.setup(cfg)
        self.assertTrue(result["created_password"])
        self.assertEqual(stat.S_IMODE((self.dir / "private").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.dir / "private" / "nested").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.dir / "private" / "nested" / "password").stat().st_mode), 0o600)

    def test_setup_refuses_unsafe_existing_password_folder(self):
        self.private_dir()
        os.chmod(self.dir / "private", 0o755)
        with self.assertRaises(Error) as caught:
            settings.setup(self.make_cfg())
        self.assertEqual(caught.exception.code, 77)
        self.assertFalse((self.dir / "private" / "password").exists())

    def test_credentials_rejects_unsafe_password_file_mode(self):
        pw = self.write_secret()
        os.chmod(pw, 0o644)
        with self.assertRaises(Error) as caught:
            settings.credentials(self.make_cfg())
        error = caught.exception
        self.assertEqual(error.code, 77)
        self.assertIn("password file", error.detail)
        self.assertNotIn(str(self.dir), error.detail)
        self.assertNotIn(str(self.dir), error.action)

    def test_credentials_rejects_unsafe_password_folder_mode(self):
        self.write_secret()
        os.chmod(self.dir / "private", 0o755)
        with self.assertRaises(Error) as caught:
            settings.credentials(self.make_cfg())
        error = caught.exception
        self.assertEqual(error.code, 77)
        self.assertIn("password folder", error.detail)
        self.assertNotIn(str(self.dir), error.detail)
        self.assertNotIn(str(self.dir), error.action)

    def test_credentials_rejects_other_owner(self):
        self.write_secret()
        with mock.patch.object(settings.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaises(Error) as caught:
                settings.credentials(self.make_cfg())
        self.assertEqual(caught.exception.code, 77)
        self.assertIn("owned by another user", caught.exception.detail)

    def test_credentials_rejects_password_symlink(self):
        target = self.write_secret("private/real-secret", "example-password\n")
        (self.dir / "private" / "password").symlink_to(target)
        with self.assertRaises(Error) as caught:
            settings.credentials(self.make_cfg())
        self.assertEqual(caught.exception.code, 78)
        self.assertIn("not a regular file", caught.exception.detail)

    def test_credentials_rejects_unsafe_repo_env_mode(self):
        self.write_secret()
        env_file = self.write_secret_file("private/repo.env", "EXAMPLE_KEY=example-value\n")
        os.chmod(env_file, 0o640)
        cfg = self.make_cfg(repo_env="private/repo.env")
        with self.assertRaises(Error) as caught:
            settings.credentials(cfg)
        error = caught.exception
        self.assertEqual(error.code, 77)
        self.assertIn("repo_env file", error.detail)
        self.assertNotIn(str(self.dir), error.detail)
        self.assertNotIn(str(self.dir), error.action)

    def test_credentials_rejects_unsafe_repo_env_folder(self):
        self.write_secret()
        env_dir = self.dir / "envdir"
        env_dir.mkdir(mode=0o700)
        env_file = env_dir / "repo.env"
        env_file.write_text("EXAMPLE_KEY=example-value\n", encoding="utf-8")
        os.chmod(env_file, 0o600)
        os.chmod(env_dir, 0o755)
        cfg = self.make_cfg(repo_env="envdir/repo.env")
        with self.assertRaises(Error) as caught:
            settings.credentials(cfg)
        error = caught.exception
        self.assertEqual(error.code, 77)
        self.assertIn("repo_env folder", error.detail)
        self.assertNotIn(str(self.dir), error.detail)

    def test_credentials_errors_have_no_paths(self):
        self.write_secret()
        self.write_secret_file("private/repo.env", "PATH=/tmp/example\n")
        cfg = self.make_cfg(repo_env="private/repo.env")
        with self.assertRaises(Error) as caught:
            settings.credentials(cfg)
        error = caught.exception
        self.assertNotIn(str(self.dir), error.detail)
        self.assertNotIn(str(self.dir), error.action)
        self.assertNotIn("private", error.detail)
        self.assertNotIn("private", error.action)

    @unittest.skipUnless(sys.platform == "darwin", "macOS ACL check")
    def test_credentials_rejects_allow_acl_on_password_file(self):
        pw = self.write_secret()
        subprocess.run(["/bin/chmod", "+a", "everyone allow read", str(pw)], check=True)
        try:
            with self.assertRaises(Error) as caught:
                settings.credentials(self.make_cfg())
            self.assertEqual(caught.exception.code, 77)
            self.assertIn("ACL", caught.exception.detail)
            self.assertNotIn(str(self.dir), caught.exception.detail)
        finally:
            subprocess.run(["/bin/chmod", "-N", str(pw)], check=False)

    @unittest.skipUnless(sys.platform == "darwin", "macOS ACL check")
    def test_credentials_rejects_allow_acl_on_password_folder(self):
        self.write_secret()
        folder = self.dir / "private"
        subprocess.run(["/bin/chmod", "+a", "everyone allow list,search", str(folder)], check=True)
        try:
            with self.assertRaises(Error) as caught:
                settings.credentials(self.make_cfg())
            self.assertEqual(caught.exception.code, 77)
            self.assertIn("folder", caught.exception.detail)
            self.assertIn("ACL", caught.exception.detail)
        finally:
            subprocess.run(["/bin/chmod", "-N", str(folder)], check=False)

    @unittest.skipUnless(sys.platform == "darwin", "macOS ACL check")
    def test_credentials_allows_deny_only_acl(self):
        pw = self.write_secret()
        subprocess.run(["/bin/chmod", "+a", "everyone deny delete", str(pw)], check=True)
        try:
            env = settings.credentials(self.make_cfg())
            self.assertIn("RESTIC_PASSWORD_FILE", env)
        finally:
            subprocess.run(["/bin/chmod", "-N", str(pw)], check=False)


if __name__ == "__main__":
    unittest.main()
