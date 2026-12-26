from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCANNER = ROOT / "tools" / "privacy_scan.py"
HOOK = ROOT / ".githooks" / "pre-push"
ZERO_SHA256 = "0" * 64

BAD_IP = ".".join(["10", "20", "30", "40"])
BAD_IPV6 = ":".join(["fe80", "", "1"])
BAD_MAC = ":".join(["00", "11", "22", "33", "44", "55"])
BAD_EMAIL = "person" + "@" + "corp" + ".com"
BAD_AT = "deploy" + "@" + "build" + ".internal"
BAD_HOME = "/" + "Users/" + "privateperson"
BAD_LINUX_HOME = "/" + "home/" + "privateperson"
BAD_WIN_HOME = "C:" + "\\" + "Users" + "\\" + "privateperson"
BAD_ROOT_HOME = "/" + "root" + "/.ssh/id"
GOOD_IP = ".".join(["192", "0", "2", "10"])
GOOD_IP2 = ".".join(["198", "51", "100", "7"])
GOOD_IPV6 = ":".join(["2001", "db8", "", "1"])
GOOD_MAC = ":".join(["00", "00", "5e", "00", "53", "01"])
GOOD_EMAIL = "person" + "@" + "example" + ".com"
GOOD_AT = "user" + "@" + "example" + ".org"
GOOD_HOME = "/" + "Users/" + "Shared" + "/" + "status.json"
GOOD_LINUX_HOME = "/" + "home/" + "user" + "/notes"


def scan(*args, cwd=None):
    return subprocess.run(
        [sys.executable, str(SCANNER), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
    )


class PrivacyScan(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name, text):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_pinned_action_is_not_a_login_address(self):
        for size in (40, 64):
            ref = "a" * size
            path = self.write("action.yml", f"  - uses: actions/checkout@{ref}\n")
            self.assertEqual(scan(path).returncode, 0)
            path.write_text(f"  - uses: actions/checkout@{ref} # person@{ref}\n")
            self.assertEqual(scan(path).returncode, 1)

    def test_flags_each_kind_without_printing_the_match(self):
        cases = (
            ("ip.txt", BAD_IP),
            ("ipv6.txt", BAD_IPV6),
            ("mac.txt", BAD_MAC),
            ("email.txt", BAD_EMAIL),
            ("at.txt", BAD_AT),
            ("home.txt", BAD_HOME),
            ("linux.txt", BAD_LINUX_HOME),
            ("win.txt", BAD_WIN_HOME),
            ("root.txt", BAD_ROOT_HOME),
        )
        for name, secret in cases:
            with self.subTest(name=name):
                self.write(name, "first line\n" + secret + "\n")
                result = scan(name, cwd=self.dir)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout + result.stderr, f"{name}:2\n")

    def test_allows_reserved_examples(self):
        lines = [
            GOOD_IP,
            GOOD_IP2,
            ".".join(["203", "0", "113", "9"]),
            GOOD_IPV6,
            GOOD_MAC,
            GOOD_EMAIL,
            GOOD_AT,
            GOOD_HOME,
            GOOD_LINUX_HOME,
            "127.0.0.1",
            "::1",
            "user@" + GOOD_IP,
            "git@github.com",
            "checkout@v4",
            "user@localhost",
            "~/.local/share/backup",
        ]
        self.write("clean.txt", "\n".join(lines) + "\n")
        result = scan(str(self.dir / "clean.txt"), cwd=self.dir)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")

    def test_commit_scan_checks_every_commit_of_range(self):
        repo = self.dir / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.run(
                ["git", *args],
                cwd=repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        git("init", "-q")
        git("config", "user.name", "tester")
        git("config", "user.email", "tester@example.invalid")
        leak = repo / "leak.txt"
        leak.write_text("safe\n", encoding="utf-8")
        git("add", "leak.txt")
        git("commit", "-q", "-m", "add clean file")
        clean = git("rev-parse", "HEAD")

        leak.write_text("safe\n" + BAD_IP + "\n", encoding="utf-8")
        git("add", "leak.txt")
        git("commit", "-q", "-m", "add leak")
        middle = git("rev-parse", "HEAD")

        leak.write_text("safe\n", encoding="utf-8")
        git("add", "leak.txt")
        git("commit", "-q", "-m", "remove leak")
        tip = git("rev-parse", "HEAD")

        clean_commit = scan("--commits", clean, cwd=repo)
        self.assertEqual(
            clean_commit.returncode, 0, clean_commit.stdout + clean_commit.stderr
        )
        self.assertEqual(clean_commit.stdout, "")

        clean_range = scan("--commits", f"{middle}..{tip}", cwd=repo)
        self.assertEqual(clean_range.returncode, 0, clean_range.stdout + clean_range.stderr)

        leaky_range = scan("--commits", f"{clean}..{tip}", cwd=repo)
        self.assertEqual(leaky_range.returncode, 1, leaky_range.stdout + leaky_range.stderr)
        self.assertEqual(leaky_range.stdout, "leak.txt:2\n")
        self.assertNotIn(BAD_IP, leaky_range.stdout + leaky_range.stderr)

        single = scan("--commits", middle, cwd=repo)
        self.assertEqual(single.returncode, 1, single.stdout + single.stderr)
        self.assertEqual(single.stdout, "leak.txt:2\n")
        self.assertNotIn(BAD_IP, single.stdout + single.stderr)

        reachable = scan("--commits", tip, cwd=repo)
        self.assertEqual(reachable.returncode, 1, reachable.stdout + reachable.stderr)
        self.assertEqual(reachable.stdout, "leak.txt:2\n")
        self.assertNotIn(BAD_IP, reachable.stdout + reachable.stderr)

        all_run = scan("--all", cwd=repo)
        self.assertEqual(all_run.returncode, 1, all_run.stdout + all_run.stderr)
        self.assertEqual(all_run.stdout, "leak.txt:2\n")

        worktree = scan(cwd=repo)
        self.assertEqual(worktree.returncode, 0, worktree.stdout + worktree.stderr)
        self.assertEqual(worktree.stdout, "")

        bad_range = scan("--commits", "no-such-ref", cwd=repo)
        self.assertEqual(bad_range.returncode, 2)

    def push_repo(self):
        repo = self.dir / "repo"
        repo.mkdir()
        scanner = repo / "tools" / "privacy_scan.py"
        scanner.parent.mkdir(parents=True)
        scanner.write_text(SCANNER.read_text(encoding="utf-8"), encoding="utf-8")

        def git(*args):
            return subprocess.run(
                ["git", *args],
                cwd=repo,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        git("init", "-q", "--object-format=sha256")
        git("config", "user.name", "tester")
        git("config", "user.email", "tester@example.invalid")
        return repo, git

    def run_hook(self, repo, stdin):
        return subprocess.run(
            [str(HOOK)],
            cwd=repo,
            input=stdin + "\n",
            capture_output=True,
            text=True,
        )

    def test_pre_push_scans_new_sha256_branch_history(self):
        repo, git = self.push_repo()
        leak = repo / "leak.txt"
        leak.write_text("safe\n", encoding="utf-8")
        git("add", "leak.txt")
        git("commit", "-q", "-m", "add clean file")
        leak.write_text("safe\n" + BAD_IP + "\n", encoding="utf-8")
        git("add", "leak.txt")
        git("commit", "-q", "-m", "add leak")
        leak.write_text("safe\n", encoding="utf-8")
        git("add", "leak.txt")
        git("commit", "-q", "-m", "remove leak")
        tip = git("rev-parse", "HEAD")
        self.assertEqual(len(tip), 64)

        result = self.run_hook(
            repo, f"refs/heads/topic {tip} refs/heads/topic {ZERO_SHA256}"
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "leak.txt:2\n")
        self.assertNotIn(BAD_IP, result.stdout + result.stderr)

    def test_pre_push_skips_sha256_zero_deleted_ref(self):
        repo, git = self.push_repo()
        (repo / "clean.txt").write_text("safe\n", encoding="utf-8")
        git("add", "clean.txt")
        git("commit", "-q", "-m", "add clean file")
        remote = git("rev-parse", "HEAD")
        self.assertEqual(len(remote), 64)

        result = self.run_hook(
            repo, f"(delete) {ZERO_SHA256} refs/heads/gone {remote}"
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout + result.stderr, "")


if __name__ == "__main__":
    unittest.main()
