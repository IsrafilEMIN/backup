import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = json.loads((ROOT / "spec" / "omp.json").read_text(encoding="utf-8"))
BUN = shutil.which("bun")
RUNNER = "\n".join(
    [
        "const mod = await import(process.env.ADAPTER_URL);",
        "let handler;",
        'mod.default({ on(name, fn) { if (name === "session_start") handler = fn; } });',
        "if (!handler) {",
        '  console.log(JSON.stringify({ error: "missing session_start handler" }));',
        "  process.exit(2);",
        "}",
        "const notices = [];",
        "const ctx = { ui: { notify(message, type) { notices.push({ message, type }); } } };",
        "await handler({}, ctx);",
        "console.log(JSON.stringify(notices));",
        "",
    ]
)


@unittest.skipUnless(BUN, "bun is required to run the omp extension")
class OmpAdapterTest(unittest.TestCase):
    def setUp(self):
        self.tmp_handle = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_handle.cleanup)
        self.tmp = Path(self.tmp_handle.name)
        self.runner = self.tmp / "runner.mjs"
        self.runner.write_text(RUNNER, encoding="utf-8")
        self.fake = self.tmp / "backup"
        self.args_log = self.tmp / "args.txt"
        self.stdout_file = self.tmp / "stdout.txt"
        self.fake.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$@" > "$ARGS_LOG"\n'
            'if [ -n "$FAKE_SLEEP" ]; then exec sleep "$FAKE_SLEEP"; fi\n'
            'cat "$FAKE_STDOUT_FILE"\n'
            'exit "$FAKE_EXIT_CODE"\n',
            encoding="utf-8",
        )
        self.fake.chmod(0o755)

    def run_adapter(self, exit_code=0, stdout=b"", sleep="", bin_path=None, status_file=None):
        self.stdout_file.write_bytes(stdout)
        if self.args_log.exists():
            self.args_log.unlink()
        env = os.environ.copy()
        env.update(
            {
                "ADAPTER_URL": (ROOT / "omp" / "index.ts").as_uri(),
                "BACKUP_BIN": str(bin_path if bin_path is not None else self.fake),
                "ARGS_LOG": str(self.args_log),
                "FAKE_STDOUT_FILE": str(self.stdout_file),
                "FAKE_EXIT_CODE": str(exit_code),
                "FAKE_SLEEP": sleep,
            }
        )
        if status_file is not None:
            env["BACKUP_STATUS_FILE"] = status_file
        else:
            env.pop("BACKUP_STATUS_FILE", None)
        proc = subprocess.run(
            [BUN, str(self.runner)],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=12,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertTrue(lines, proc.stderr)
        return json.loads(lines[-1])

    def test_spec_cases(self):
        for case in SPEC["cases"]:
            if "stdout_raw" in case:
                raw = case["stdout_raw"].encode("utf-8")
            else:
                raw = json.dumps(case["stdout"]).encode("utf-8")
            sleep = str(case.get("sleep_seconds", ""))
            started = time.monotonic()
            notices = self.run_adapter(
                exit_code=case["exit"] if case["exit"] is not None else 0,
                stdout=raw,
                sleep=sleep,
            )
            if sleep:
                self.assertLess(time.monotonic() - started, 4.0, case["name"])
            self.assertTrue(all(item["type"] == "warning" for item in notices), case["name"])
            self.assertEqual([item["message"] for item in notices], case["expected"], case["name"])
            args = self.args_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(args, ["status", "--published", "--json"], case["name"])

    def test_explicit_status_file_is_passed(self):
        payload = {
            "format": 1,
            "program": "backup",
            "state": "attention",
            "facts": [],
            "messages": [{"id": "x", "text": "a problem", "do": "", "since": "2027-01-04T19:00:00Z"}],
        }
        notices = self.run_adapter(exit_code=1, stdout=json.dumps(payload).encode("utf-8"), status_file="/tmp/status.json")
        self.assertEqual([item["message"] for item in notices], ["a problem"])
        args = self.args_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(args, ["status", "--published", "/tmp/status.json", "--json"])

    def test_missing_command_shows_one_line(self):
        notices = self.run_adapter(bin_path=self.tmp / "missing-backup")
        self.assertEqual([item["message"] for item in notices], [SPEC["did_not_answer"]])
        self.assertEqual([item["type"] for item in notices], ["warning"])


if __name__ == "__main__":
    unittest.main()
