import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / "tools" / "release.py"
ENTRIES = (
    "backup",
    "core.py",
    "settings",
    "collect",
    "reports",
    "storage",
    "omp",
    "power",
    "spec",
    "exit-codes",
    "README.md",
    "LICENSE",
    "example-config.yml",
)
FOLDERS = ("settings", "collect", "reports", "storage", "omp", "power", "spec")
FILES = (
    "backup",
    "core.py",
    "exit-codes",
    "README.md",
    "LICENSE",
    "example-config.yml",
)


class ReleasePackage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.root = self.dir / "repo"
        self.root.mkdir()
        for name in FILES:
            (self.root / name).write_text(f"{name} content\n", encoding="utf-8")
        os.chmod(self.root / "backup", 0o755)
        for folder in FOLDERS:
            (self.root / folder).mkdir()
            (self.root / folder / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
            (self.root / folder / "extra.txt").write_text("extra\n", encoding="utf-8")
        (self.root / "settings" / "__pycache__").mkdir()
        (self.root / "settings" / "__pycache__" / "junk.pyc").write_bytes(b"\x00junk")
        (self.root / ".DS_Store").write_bytes(b"\x00junk")
        (self.root / "Makefile").write_text("test:\n\ttrue\n", encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_x.py").write_text("pass\n", encoding="utf-8")
        (self.root / "tools").mkdir()
        (self.root / "tools" / "release.py").write_text("pass\n", encoding="utf-8")
        (self.root / ".github").mkdir()
        (self.root / ".github" / "ci.yml").write_text("name: x\n", encoding="utf-8")

    def run_release(self, *args):
        return subprocess.run(
            [sys.executable, str(RELEASE), "--root", str(self.root), *args],
            capture_output=True,
            text=True,
        )

    def test_packages_only_release_entries_and_checksum(self):
        out = self.dir / "dist" / "backup.tar.gz"
        result = self.run_release("--output", str(out))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = out.read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        self.assertIn(digest, result.stdout)
        self.assertEqual(
            (out.parent / "backup.tar.gz.sha256").read_text(encoding="utf-8"),
            f"{digest}  backup.tar.gz\n",
        )
        with tarfile.open(out, "r:gz") as archive:
            members = archive.getmembers()
        names = {member.name.rstrip("/") for member in members}
        self.assertIn("backup", names)
        self.assertIn("settings/__init__.py", names)
        self.assertIn("spec/extra.txt", names)
        self.assertFalse(any(name.startswith("tests/") for name in names))
        self.assertFalse(any(name.startswith("tools/") for name in names))
        self.assertFalse(any(name.startswith(".github/") for name in names))
        self.assertNotIn("Makefile", names)
        self.assertNotIn(".DS_Store", names)
        self.assertFalse(any("__pycache__" in name for name in names))
        self.assertFalse(any(name.endswith(".pyc") for name in names))
        self.assertEqual({name.split("/", 1)[0] for name in names}, set(ENTRIES))
        by_name = {member.name.rstrip("/"): member for member in members}
        self.assertEqual(by_name["backup"].mode & 0o777, 0o755)
        for name in ("core.py", "README.md", "LICENSE", "example-config.yml", "exit-codes", "settings/__init__.py"):
            self.assertEqual(by_name[name].mode & 0o777, 0o644)
        for member in members:
            self.assertEqual(member.uid, 0)
            self.assertEqual(member.gid, 0)
            self.assertEqual(member.mtime, 0)

    def test_output_is_reproducible(self):
        first = self.dir / "one" / "backup.tar.gz"
        second = self.dir / "two" / "backup.tar.gz"
        self.assertEqual(self.run_release("--output", str(first)).returncode, 0)
        self.assertEqual(self.run_release("--output", str(second)).returncode, 0)
        self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_missing_entry_fails_without_output(self):
        shutil.rmtree(self.root / "storage")
        out = self.dir / "dist" / "backup.tar.gz"
        result = self.run_release("--output", str(out))
        self.assertEqual(result.returncode, 2)
        self.assertIn("missing release entry: storage", result.stderr)
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
