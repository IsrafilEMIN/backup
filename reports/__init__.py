import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core import Error, atomic, stamp

FORMAT = 1
PROGRAM = "backup"
DEFAULT_STATUS = "/Users/Shared/underground-status/backup.json"
DEFAULT_DATA_DIR = "~/.local/share/backup"
DEFAULT_LATE_AFTER = 48 * 3600
DEFAULT_LOG_DAYS = 30
ALERT_TIMEOUT = 10.0
FOLLOW_POLL = 0.2
LEVELS = ("info", "warning", "error")


def _parse_time(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _now():
    parsed = _parse_time(stamp())
    if parsed is None:
        raise Error(70, "clock returned an invalid UTC timestamp", "check the system clock")
    return parsed


def _late_after(cfg):
    value = cfg.get("late_after", DEFAULT_LATE_AFTER)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return DEFAULT_LATE_AFTER


def _log_days(cfg):
    value = cfg.get("log_days", DEFAULT_LOG_DAYS)
    try:
        return int(value)
    except (TypeError, ValueError):
        return DEFAULT_LOG_DAYS


def _data_dir(cfg):
    raw = cfg.get("data_dir") or DEFAULT_DATA_DIR
    return Path(os.path.expanduser(str(raw)))


def _status_file(cfg):
    return str(cfg.get("status_file") or DEFAULT_STATUS)


def _span_text(moment, now):
    if moment is None:
        return None
    seconds = int((now - moment).total_seconds())
    if seconds < 60:
        return None
    for name, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            amount = seconds // size
            return f"{amount} {name}{'' if amount == 1 else 's'}"
    return None


def _age_text(moment, now):
    if moment is None:
        return "never"
    span = _span_text(moment, now)
    return "just now" if span is None else f"{span} ago"


def _source_names(cfg, state):
    return sorted(cfg.get("sources", state.get("sources", {})))


def _failure_messages(state):
    failures = state.get("failures")
    if not isinstance(failures, dict):
        return []
    messages = []
    for key in sorted(failures):
        value = failures.get(key)
        if not isinstance(value, dict):
            continue
        message = {
            "id": str(value.get("id", key)),
            "text": str(value.get("text", "")),
            "do": str(value.get("do", "")),
            "since": str(value.get("since", "")),
        }
        messages.append((str(key), message))
    return messages


def _derived_messages(cfg, state, now):
    failures = state.get("failures") if isinstance(state.get("failures"), dict) else {}
    keys = [str(k) for k in failures]
    if any(":" not in key for key in keys):
        return []
    late_after = _late_after(cfg)
    sources = state.get("sources") if isinstance(state.get("sources"), dict) else {}
    started = _parse_time(state.get("started_at")) or now
    messages = []
    for name in _source_names(cfg, state):
        if any(key.endswith(":" + name) for key in keys):
            continue
        entry = sources.get(name) if isinstance(sources.get(name), dict) else {}
        good_at = _parse_time(entry.get("good_at"))
        if good_at is None:
            messages.append(
                {
                    "id": f"missing:{name}",
                    "text": f"no good copy of {name} exists",
                    "do": "run: backup run",
                    "since": _iso(started),
                }
            )
            continue
        threshold = good_at + timedelta(seconds=late_after)
        if now > threshold:
            span = _span_text(good_at, now) or "less than a minute"
            messages.append(
                {
                    "id": f"late:{name}",
                    "text": f"the last good copy of {name} is {span} old",
                    "do": "run: backup run",
                    "since": _iso(threshold),
                }
            )
    return messages


def _messages(cfg, state, now):
    messages = []
    seen = set()
    for _key, message in _failure_messages(state):
        if message["id"] in seen:
            continue
        seen.add(message["id"])
        messages.append(message)
    for message in _derived_messages(cfg, state, now):
        if message["id"] in seen:
            continue
        seen.add(message["id"])
        messages.append(message)
    return messages


def _facts(cfg, state, now):
    sources = state.get("sources") if isinstance(state.get("sources"), dict) else {}
    failures = state.get("failures") if isinstance(state.get("failures"), dict) else {}
    facts = []
    for name in _source_names(cfg, state):
        entry = sources.get(name) if isinstance(sources.get(name), dict) else {}
        good_at = _parse_time(entry.get("good_at"))
        restore_at = _parse_time(entry.get("restore_at"))
        facts.append({"name": f"{name} last good copy", "text": _age_text(good_at, now)})
        facts.append({"name": f"{name} last restore test", "text": _age_text(restore_at, now)})
        latest = entry.get("last_failure")
        for key, failure in failures.items():
            if ":" not in key or key.endswith(":" + name):
                if not latest or failure["since"] > latest["since"]:
                    latest = failure
        facts.append({"name": f"{name} last failure", "text": latest["text"] if latest else "none"})
    return facts


def _status_at(cfg, state, now):
    messages = _messages(cfg, state, now)
    return {
        "format": FORMAT,
        "program": PROGRAM,
        "state": "attention" if messages else "ok",
        "facts": _facts(cfg, state, now),
        "messages": messages,
    }


def status(cfg, state):
    return _status_at(cfg or {}, state or {}, _now())


def publish(cfg, state):
    cfg = cfg or {}
    state = state or {}
    now = _now()
    generated_at = _iso(now)
    summary = _status_at(cfg, state, now)
    summary["generated_at"] = generated_at
    summary["late_after"] = _late_after(cfg)
    data = (json.dumps(summary, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    atomic(_status_file(cfg), data, public=True)
    return summary


def _read_published(path):
    target = Path(path)
    try:
        if target.is_symlink():
            raise Error(78, f"published status file is a symlink: {path}", "run: backup run as the owner")
        raw = target.read_bytes()
    except FileNotFoundError:
        raise Error(78, f"published status file is missing: {path}", "run: backup run as the owner")
    except OSError as exc:
        raise Error(78, f"published status file is unreadable: {path} ({exc.strerror or 'error'})", "run: backup run as the owner")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise Error(78, f"published status file is not valid JSON: {path}", "run: backup run as the owner")
    valid = (
        isinstance(data, dict)
        and data.get("format") == FORMAT
        and data.get("program") == PROGRAM
        and data.get("state") in ("ok", "attention")
        and isinstance(data.get("facts"), list)
        and isinstance(data.get("messages"), list)
        and isinstance(data.get("generated_at"), str)
        and _parse_time(data.get("generated_at")) is not None
        and not isinstance(data.get("late_after"), bool)
        and isinstance(data.get("late_after"), (int, float))
        and data["late_after"] >= 0
    )
    if not valid:
        raise Error(78, f"published status file is not valid format-1 JSON: {path}", "run: backup run as the owner")
    return data


def published(path):
    data = _read_published(path)
    now = _now()
    generated_at = _parse_time(data["generated_at"])
    late_after = int(data["late_after"])
    threshold = generated_at + timedelta(seconds=late_after)
    if now > threshold:
        messages = [dict(m) for m in data["messages"] if isinstance(m, dict)]
        if not any(m.get("id") == "published:late" for m in messages):
            messages.append(
                {
                    "id": "published:late",
                    "text": f"the backup status was last written {_age_text(generated_at, now)}",
                    "do": "run: backup run",
                    "since": _iso(threshold),
                }
            )
        data["messages"] = messages
        data["state"] = "attention"
    return data


def _event(message, event, program):
    return {
        "format": FORMAT,
        "program": program,
        "event": event,
        "id": message["id"],
        "text": message["text"],
        "do": message["do"],
        "since": message["since"],
    }


def _alert_argv(cfg):
    value = cfg.get("alert")
    if not isinstance(value, (list, tuple)) or not value:
        return None
    if not all(isinstance(part, str) for part in value) or not value[0]:
        return None
    return list(value)


def _deliver(argv, payload, timeout):
    data = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    try:
        result = subprocess.run(
            argv,
            input=data,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return result.returncode == 0


def notify(cfg, state, commit):
    cfg = cfg or {}
    state = state if isinstance(state, dict) else {}
    argv = _alert_argv(cfg)
    if argv is None:
        return 0
    alerts = state.get("alerts")
    if not isinstance(alerts, dict):
        alerts = {"begun": {}, "pending": []}
        state["alerts"] = alerts
    begun = alerts.get("begun")
    if not isinstance(begun, dict):
        begun = {}
        alerts["begun"] = begun
    pending = alerts.get("pending")
    if not isinstance(pending, list):
        pending = []
        alerts["pending"] = pending

    now = _now()
    messages = _messages(cfg, state, now)
    current = {message["id"]: message for message in messages}
    changed = False

    for message_id, message in current.items():
        if message_id not in begun:
            begun[message_id] = dict(message)
            pending.append(_event(message, "begin", PROGRAM))
            changed = True
    for message_id in list(begun):
        if message_id not in current:
            old = begun.pop(message_id)
            if isinstance(old, dict) and "id" in old:
                pending.append(_event(old, "end", PROGRAM))
            changed = True
    if changed:
        commit()

    delivered = 0
    while pending:
        event = pending[0]
        if not isinstance(event, dict) or not _deliver(argv, event, ALERT_TIMEOUT):
            break
        pending.pop(0)
        delivered += 1
    if delivered:
        commit()
    return delivered


def _log_path(cfg):
    return _data_dir(cfg) / "log.jsonl"


def _make_data_dir(cfg):
    path = _data_dir(cfg)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def _oldest_expired(path, cutoff):
    try:
        with open(path, "rb") as stream:
            for raw in stream:
                if not raw.strip():
                    continue
                try:
                    entry = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return True
                when = _parse_time(entry.get("time")) if isinstance(entry, dict) else None
                return when is None or when < cutoff
    except OSError:
        return False
    return False


def _read_log_lines(path):
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return []
    entries = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _cutoff(cfg, now):
    days = _log_days(cfg)
    if days <= 0:
        return None
    return now - timedelta(days=days)


def _retained(entries, cutoff):
    kept = []
    for entry in entries:
        when = _parse_time(entry.get("time"))
        if cutoff is not None and (when is None or when < cutoff):
            continue
        kept.append(entry)
    return kept


def _write_log_entries(path, entries):
    data = b"".join(
        (json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        for entry in entries
    )
    atomic(path, data, public=False)


def log(cfg, run, block, level, text):
    cfg = cfg or {}
    if level not in LEVELS:
        raise ValueError(f"unknown log level: {level!r}")
    entry = {
        "format": FORMAT,
        "time": stamp(),
        "level": level,
        "run": "" if run is None else str(run),
        "block": str(block),
        "text": str(text),
    }
    directory = _make_data_dir(cfg)
    path = directory / "log.jsonl"
    cutoff = _cutoff(cfg, _now())
    if cutoff is not None and _oldest_expired(path, cutoff):
        kept = _retained(_read_log_lines(path), cutoff)
        kept.append(entry)
        _write_log_entries(path, kept)
        return entry
    line = (json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)
    return entry


def _print_log_line(entry, json_mode, stream):
    if json_mode:
        stream.write(json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n")
    else:
        text = str(entry.get("text", "")).replace("\n", " ")
        stream.write(f"{entry.get('time', '')} {entry.get('level', '')} {entry.get('block', '')}: {text}\n")
    stream.flush()


def _matches(entry, run):
    return run is None or run == "" or str(entry.get("run", "")) == str(run)


def _filter(entries, last, run):
    selected = [entry for entry in entries if _matches(entry, run)]
    if last is not None and int(last) > 0:
        selected = selected[-int(last):]
    return selected


def _follow_lines(path, run, json_mode, stream):
    path = Path(path)
    offset = 0
    inode = None
    partial = b""
    try:
        stat = path.stat()
    except OSError:
        stat = None
    if stat is not None:
        offset = stat.st_size
        inode = (stat.st_dev, stat.st_ino)
    while True:
        try:
            stat = path.stat()
        except OSError:
            stat = None
        if stat is None:
            time.sleep(FOLLOW_POLL)
            continue
        identity = (stat.st_dev, stat.st_ino)
        if inode is not None and identity != inode:
            offset = 0
            partial = b""
        elif stat.st_size < offset:
            offset = 0
            partial = b""
        inode = identity
        if stat.st_size > offset:
            with open(path, "rb") as fh:
                fh.seek(offset)
                chunk = fh.read()
            offset += len(chunk)
            partial += chunk
            while b"\n" in partial:
                raw, partial = partial.split(b"\n", 1)
                try:
                    entry = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(entry, dict) and _matches(entry, run):
                    _print_log_line(entry, json_mode, stream)
        time.sleep(FOLLOW_POLL)


def logs(cfg, last, run, follow, json_mode):
    cfg = cfg or {}
    path = _log_path(cfg)
    entries = _read_log_lines(path)
    selected = _filter(entries, last, run)
    stream = sys.stdout
    for entry in selected:
        _print_log_line(entry, json_mode, stream)
    if not follow:
        return
    try:
        _follow_lines(path, run, json_mode, stream)
    except KeyboardInterrupt:
        return
