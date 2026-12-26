import contextlib
import copy
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import reports
from core import Error

SPEC = json.loads((ROOT / "spec" / "reports.json").read_text(encoding="utf-8"))


def read_jsonl(path):
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


class ReportsTest(unittest.TestCase):
    def setUp(self):
        self.tmp_handle = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_handle.cleanup)
        self.tmp = Path(self.tmp_handle.name)
        self.set_stamp(SPEC["now"])

    def set_stamp(self, value):
        old = reports.stamp
        reports.stamp = lambda: value
        self.addCleanup(setattr, reports, "stamp", old)

    def make_alert(self, body):
        path = self.tmp / "alert.py"
        path.write_text(body, encoding="utf-8")
        return path

    def alert_script(self):
        return self.make_alert(
            "import json, os, sys\n"
            "log, flag = sys.argv[1], sys.argv[2]\n"
            "data = sys.stdin.read()\n"
            "print('secret-token')\n"
            "print('secret-token', file=sys.stderr)\n"
            "if os.path.exists(flag):\n"
            "    sys.exit(1)\n"
            "with open(log, 'a', encoding='utf-8') as stream:\n"
            "    stream.write(json.dumps(json.loads(data)) + '\\n')\n"
        )

    def test_status_spec_cases(self):
        for case in SPEC["status"]:
            self.set_stamp(SPEC["now"])
            result = reports.status(copy.deepcopy(case["cfg"]), copy.deepcopy(case["state"]))
            self.assertEqual(result["format"], 1, case["name"])
            self.assertEqual(result["program"], "backup", case["name"])
            self.assertEqual(result["state"], case["expect"]["state"], case["name"])
            self.assertEqual([m["id"] for m in result["messages"]], case["expect"]["message_ids"], case["name"])
            if "facts" in case["expect"]:
                self.assertEqual(result["facts"], case["expect"]["facts"], case["name"])
            if "message" in case["expect"]:
                self.assertEqual(result["messages"][0], case["expect"]["message"], case["name"])

    def test_recovered_failure_remains_a_fact_not_an_alert(self):
        failure = {"id": "save:home", "text": "saving home failed",
                   "since": "2027-01-03T20:00:00Z", "do": "check the folder"}
        state = {"sources": {"home": {"good_at": SPEC["now"], "last_failure": failure}}, "failures": {}}
        result = reports.status({"sources": {"home": {}}}, state)
        self.assertIn({"name": "home last failure", "text": failure["text"]}, result["facts"])
        self.assertEqual(result["messages"], [])
        self.assertEqual(result["state"], "ok")

    def test_status_empty(self):
        result = reports.status({}, {})
        self.assertEqual(result, {"format": 1, "program": "backup", "state": "ok", "facts": [], "messages": []})

    def test_status_does_not_mutate_state(self):
        state = {"sources": {"home": {}}, "failures": {}, "started_at": "2027-01-01T00:00:00Z"}
        before = copy.deepcopy(state)
        reports.status({"sources": {"home": {}}, "late_after": 1}, state)
        self.assertEqual(state, before)

    def test_publish_writes_public_atomic_summary(self):
        status_file = self.tmp / "backup.json"
        cfg = {"sources": {"home": {}}, "late_after": 7200, "status_file": str(status_file)}
        state = {
            "started_at": "2027-01-01T00:00:00Z",
            "sources": {"home": {"good_at": "2027-01-04T19:00:00Z", "restore_at": None}},
            "failures": {},
        }
        summary = reports.publish(cfg, state)
        self.assertEqual(summary["generated_at"], SPEC["now"])
        self.assertEqual(summary["late_after"], 7200)
        self.assertEqual(summary["state"], "ok")
        data = json.loads(status_file.read_text(encoding="utf-8"))
        self.assertEqual(data, summary)
        self.assertEqual(status_file.stat().st_mode & 0o777, 0o644)
        checked = reports.published(status_file)
        self.assertEqual(checked["state"], "ok")
        self.assertEqual(checked["messages"], [])

    def test_published_spec_cases(self):
        status_file = self.tmp / "backup.json"
        for case in SPEC["published"]:
            self.set_stamp(SPEC["now"])
            payload = {
                "format": 1,
                "program": "backup",
                "state": "ok",
                "facts": [],
                "messages": [],
                "generated_at": case["generated_at"],
                "late_after": case["late_after"],
            }
            status_file.write_text(json.dumps(payload), encoding="utf-8")
            result = reports.published(status_file)
            self.assertEqual(result["state"], case["expect_state"], case["name"])
            self.assertEqual([m["id"] for m in result["messages"]], case["expect_ids"], case["name"])
            if "expect_since" in case:
                self.assertEqual(result["messages"][0]["since"], case["expect_since"], case["name"])

    def test_published_errors(self):
        missing = self.tmp / "missing.json"
        with self.assertRaises(Error) as caught:
            reports.published(missing)
        self.assertEqual(caught.exception.code, 78)
        self.assertTrue(caught.exception.action)
        bad = self.tmp / "bad.json"
        bad.write_text("{", encoding="utf-8")
        with self.assertRaises(Error) as caught:
            reports.published(bad)
        self.assertEqual(caught.exception.code, 78)
        wrong = self.tmp / "wrong.json"
        wrong.write_text(json.dumps({"format": 2, "program": "backup", "state": "ok", "facts": [], "messages": []}), encoding="utf-8")
        with self.assertRaises(Error) as caught:
            reports.published(wrong)
        self.assertEqual(caught.exception.code, 78)
        target = self.tmp / "real.json"
        target.write_text("{}", encoding="utf-8")
        link = self.tmp / "link.json"
        link.symlink_to(target)
        with self.assertRaises(Error) as caught:
            reports.published(link)
        self.assertEqual(caught.exception.code, 78)

    def test_notify_queues_retries_and_ends(self):
        script = self.alert_script()
        log_path = self.tmp / "events.jsonl"
        flag = self.tmp / "down"
        flag.write_text("", encoding="utf-8")
        cfg = {
            "sources": {"home": {}},
            "late_after": 172800,
            "alert": [sys.executable, str(script), str(log_path), str(flag)],
        }
        state = {
            "started_at": "2027-01-01T00:00:00Z",
            "sources": {"home": {"good_at": "2027-01-04T10:00:00Z", "restore_at": None}},
            "failures": {
                "save:home": {
                    "id": "save:home",
                    "text": "saving home failed",
                    "do": "read: backup log --run 118",
                    "since": "2027-01-04T19:00:00Z",
                }
            },
        }
        commits = []

        def commit():
            commits.append(copy.deepcopy(state))

        self.assertEqual(reports.notify(cfg, state, commit), 0)
        self.assertEqual(len(commits), 1)
        self.assertEqual(len(state["alerts"]["pending"]), 1)
        self.assertEqual(state["alerts"]["pending"][0]["event"], "begin")
        self.assertFalse(log_path.exists())
        self.assertEqual(state["alerts"]["begun"]["save:home"]["text"], "saving home failed")

        flag.unlink()
        self.assertEqual(reports.notify(cfg, state, commit), 1)
        self.assertEqual(len(commits), 2)
        self.assertEqual(state["alerts"]["pending"], [])
        events = read_jsonl(log_path)
        self.assertEqual(len(events), 1)
        self.assertEqual(set(events[0]), {"format", "program", "event", "id", "text", "do", "since"})
        self.assertEqual(events[0]["event"], "begin")
        self.assertEqual(events[0]["program"], "backup")
        self.assertEqual(events[0]["format"], 1)
        self.assertEqual(events[0]["id"], "save:home")

        self.assertEqual(reports.notify(cfg, state, commit), 0)
        self.assertEqual(len(read_jsonl(log_path)), 1)

        state["sources"]["home"]["good_at"] = "2027-01-04T19:50:00Z"
        state["failures"].clear()
        flag.write_text("", encoding="utf-8")
        self.assertEqual(reports.notify(cfg, state, commit), 0)
        self.assertEqual(state["alerts"]["pending"][-1]["event"], "end")
        self.assertNotIn("save:home", state["alerts"]["begun"])

        flag.unlink()
        self.assertEqual(reports.notify(cfg, state, commit), 1)
        events = read_jsonl(log_path)
        self.assertEqual([e["event"] for e in events], ["begin", "end"])
        self.assertEqual(events[1]["id"], "save:home")
        self.assertEqual(reports.notify(cfg, state, commit), 0)
        self.assertNotIn("secret-token", json.dumps(state))

    def test_notify_keeps_begin_before_end_when_down(self):
        script = self.alert_script()
        log_path = self.tmp / "events.jsonl"
        flag = self.tmp / "down"
        flag.write_text("", encoding="utf-8")
        cfg = {
            "sources": {"home": {}},
            "late_after": 172800,
            "alert": [sys.executable, str(script), str(log_path), str(flag)],
        }
        state = {
            "started_at": "2027-01-01T00:00:00Z",
            "sources": {"home": {"good_at": "2027-01-04T19:50:00Z", "restore_at": None}},
            "failures": {
                "save:home": {
                    "id": "save:home",
                    "text": "saving home failed",
                    "do": "read: backup log --run 118",
                    "since": "2027-01-04T19:00:00Z",
                }
            },
        }

        def commit():
            pass

        self.assertEqual(reports.notify(cfg, state, commit), 0)
        state["failures"].clear()
        self.assertEqual(reports.notify(cfg, state, commit), 0)
        self.assertEqual([e["event"] for e in state["alerts"]["pending"]], ["begin", "end"])
        flag.unlink()
        self.assertEqual(reports.notify(cfg, state, commit), 2)
        self.assertEqual([e["event"] for e in read_jsonl(log_path)], ["begin", "end"])

    def test_notify_wake_failure_fires_once(self):
        script = self.alert_script()
        log_path = self.tmp / "events.jsonl"
        flag = self.tmp / "never"
        cfg = {
            "sources": {"home": {}, "work": {}},
            "late_after": 172800,
            "alert": [sys.executable, str(script), str(log_path), str(flag)],
        }
        state = {
            "started_at": "2027-01-01T00:00:00Z",
            "sources": {"home": {}, "work": {}},
            "failures": {
                "wake": {
                    "id": "wake",
                    "text": "the server did not wake",
                    "do": "run: backup run",
                    "since": "2027-01-04T19:00:00Z",
                }
            },
        }
        commits = []
        self.assertEqual(reports.notify(cfg, state, lambda: commits.append(1)), 1)
        self.assertEqual(len(commits), 2)
        events = read_jsonl(log_path)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["id"], "wake")
        self.assertEqual(events[0]["event"], "begin")
        self.assertEqual(reports.notify(cfg, state, lambda: None), 0)
        self.assertEqual(len(read_jsonl(log_path)), 1)

    def test_notify_unset_alert_does_nothing(self):
        state = {"failures": {"wake": {"id": "wake", "text": "x", "do": "y", "since": "2027-01-04T19:00:00Z"}}}
        commits = []
        self.assertEqual(reports.notify({"sources": {}}, state, lambda: commits.append(1)), 0)
        self.assertNotIn("alerts", state)
        self.assertEqual(commits, [])

    def test_notify_failure_is_local_and_timeout_bounded(self):
        slow = self.make_alert("import time\ntime.sleep(5)\nprint('secret-token')\n")
        log_path = self.tmp / "events.jsonl"
        cfg = {
            "sources": {"home": {}},
            "alert": [sys.executable, str(slow)],
        }
        state = {
            "started_at": "2027-01-01T00:00:00Z",
            "sources": {"home": {}},
            "failures": {},
        }
        old_timeout = reports.ALERT_TIMEOUT
        reports.ALERT_TIMEOUT = 0.2
        self.addCleanup(setattr, reports, "ALERT_TIMEOUT", old_timeout)
        out, err = io.StringIO(), io.StringIO()
        start = time.monotonic()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            delivered = reports.notify(cfg, state, lambda: None)
        elapsed = time.monotonic() - start
        self.assertEqual(delivered, 0)
        self.assertLess(elapsed, 1.5)
        self.assertEqual(len(state["alerts"]["pending"]), 1)
        self.assertNotIn("secret-token", out.getvalue() + err.getvalue() + json.dumps(state))
        self.assertEqual(state["alerts"]["pending"][0]["id"], "missing:home")

        missing_cfg = {"sources": {"home": {}}, "alert": [str(self.tmp / "no-such-command")]}
        self.assertEqual(reports.notify(missing_cfg, state, lambda: None), 0)
        self.assertEqual(len(state["alerts"]["pending"]), 1)

    def test_log_appends_format_and_logs_filters(self):
        data_dir = self.tmp / "data"
        cfg = {"data_dir": str(data_dir), "log_days": 30}
        first = reports.log(cfg, "118", "save", "error", "the server did not answer")
        self.assertEqual(first, {
            "format": 1,
            "time": SPEC["now"],
            "level": "error",
            "run": "118",
            "block": "save",
            "text": "the server did not answer",
        })
        log_file = data_dir / "log.jsonl"
        self.assertEqual(log_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(read_jsonl(log_file), [first])
        reports.log(cfg, 119, "check", "info", "all packs verified")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reports.logs(cfg, None, None, False, False)
        lines = out.getvalue().splitlines()
        self.assertEqual(lines, [
            f"{SPEC['now']} error save: the server did not answer",
            f"{SPEC['now']} info check: all packs verified",
        ])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reports.logs(cfg, 1, None, False, True)
        selected = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([e["run"] for e in selected], ["119"])
        self.assertEqual(set(selected[0]), {"format", "time", "level", "run", "block", "text"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reports.logs(cfg, None, "118", False, False)
        self.assertEqual(out.getvalue(), f"{SPEC['now']} error save: the server did not answer\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reports.logs(cfg, None, "404", False, False)
        self.assertEqual(out.getvalue(), "")
        with self.assertRaises(ValueError):
            reports.log(cfg, "1", "save", "debug", "bad")

    def test_log_retention_prunes_old_and_malformed_lines(self):
        spec = SPEC["log"]
        data_dir = self.tmp / "data"
        data_dir.mkdir(mode=0o700)
        log_file = data_dir / "log.jsonl"
        old = {"format": 1, "time": spec["old_time"], "level": "info", "run": "1", "block": "save", "text": "old"}
        keep = {"format": 1, "time": spec["keep_time"], "level": "warning", "run": "1", "block": "save", "text": "keep"}
        log_file.write_text(json.dumps(old) + "\n" + "broken\n" + json.dumps(keep) + "\n", encoding="utf-8")
        cfg = {"data_dir": str(data_dir), "log_days": spec["log_days"]}
        reports.log(cfg, "2", "save", "info", "new")
        entries = read_jsonl(log_file)
        self.assertEqual([e["time"] for e in entries], [spec["keep_time"], SPEC["now"]])
        self.assertEqual([e["text"] for e in entries], ["keep", "new"])

        cfg["log_days"] = 0
        log_file.write_text(json.dumps(old) + "\n", encoding="utf-8")
        reports.log(cfg, "3", "save", "info", "newer")
        entries = read_jsonl(log_file)
        self.assertEqual([e["time"] for e in entries], [spec["old_time"], SPEC["now"]])

    def test_logs_follow_prints_appended_lines(self):
        data_dir = self.tmp / "data"
        cfg = {"data_dir": str(data_dir), "log_days": 30}
        reports.log(cfg, "1", "save", "info", "first")
        out_path = self.tmp / "follow.out"
        code = f"import reports; reports.logs({cfg!r}, None, '1', True, True)"
        with out_path.open("wb") as out:
            proc = subprocess.Popen(
                [sys.executable, "-c", code],
                cwd=str(ROOT),
                stdout=out,
                stderr=subprocess.PIPE,
            )
        try:
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                if out_path.exists() and len(out_path.read_text(encoding="utf-8").splitlines()) >= 1:
                    break
                time.sleep(0.05)
            self.assertEqual([json.loads(l)["text"] for l in out_path.read_text(encoding="utf-8").splitlines()], ["first"])
            reports.log(cfg, "2", "check", "info", "other run")
            reports.log(cfg, "1", "check", "warning", "second")
            deadline = time.monotonic() + 4
            lines = []
            while time.monotonic() < deadline:
                lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines() if line.strip()]
                if len(lines) >= 2:
                    break
                time.sleep(0.05)
            self.assertEqual([e["text"] for e in lines], ["first", "second"])
            self.assertEqual([e["run"] for e in lines], ["1", "1"])
        finally:
            proc.terminate()
            try:
                _, err = proc.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                _, err = proc.communicate(timeout=3)
            self.assertEqual(err, b"")

    def test_logs_missing_file_prints_nothing(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reports.logs({"data_dir": str(self.tmp / "none")}, None, None, False, False)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
