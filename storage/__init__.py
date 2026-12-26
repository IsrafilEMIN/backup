from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import collect
import settings
from core import Error, stamp

__all__ = ["execute"]

_ARCHIVE = ".tar"
_HEX_ID = re.compile(r"^[0-9a-fA-F]{4,64}$")
_SNAPSHOT_ID = re.compile(r"snapshot\s+([0-9a-fA-F]{8,64})\s+saved")
_UNREACHABLE = re.compile(
    r"connection refused|connection timed out|connection reset|no route to host"
    r"|could not resolve|name or service not known|no such host"
    r"|network is unreachable|network unreachable|network is down|host is down"
    r"|operation timed out|i/o timeout|dial tcp|ssh: connect|failed to dial"
    r"|failed to connect|unable to connect|connection closed|connection lost"
    r"|host key verification failed|permission denied \(publickey"
    r"|tls handshake|server misbehaving"
)


def _read_command(cfg, name):
    return [
        sys.executable,
        str(Path(__file__).resolve().parents[1] / "backup"),
        "read",
        name,
        "--config",
        cfg["_config"],
    ]


def _stdin_filename(name):
    return name + _ARCHIVE


def _dump_path(name):
    return "/" + name + _ARCHIVE


def _env(creds):
    env = {key: value for key, value in os.environ.items() if not key.startswith("RESTIC_")}
    env.update(creds)
    return env


def _stderr_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


def _restic_failure(code, stderr, what):
    lower = _stderr_text(stderr).lower()
    if code == 12:
        return Error(
            78,
            f"{what}: the repository password was refused",
            "check password_file and repo_env",
        )
    if code == 11:
        return Error(
            75,
            f"{what}: the repository is locked by another run",
            "wait for the other run to finish, then retry",
        )
    if code == 10:
        return Error(
            1,
            f"{what}: the repository does not exist",
            "run: backup init, or check the repo setting",
        )
    if _UNREACHABLE.search(lower):
        return Error(
            69,
            f"{what}: the repository could not be reached",
            "check the network and the repo address, then retry",
        )
    return Error(1, f"{what} (restic exit {code})", "read the detail and fix the cause")


def _run_restic(creds, args, what):
    try:
        return subprocess.run(
            ["restic", *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_env(creds),
        )
    except FileNotFoundError:
        raise Error(
            78,
            "restic is not installed or not on PATH",
            "install restic and make sure it is on PATH",
        ) from None
    except OSError:
        raise Error(
            78,
            "restic could not be started",
            "install restic and make sure it can run",
        ) from None


def _known_source(cfg, name):
    sources = cfg.get("sources")
    if not isinstance(sources, dict) or not isinstance(name, str) or name not in sources:
        raise Error(78, "unknown source", "use a configured source name")


def _lookup(state, name):
    sources = state.get("sources")
    if not isinstance(sources, dict):
        return None
    entry = sources.get(name)
    return entry if isinstance(entry, dict) else None


def _entry(state, name):
    sources = state.get("sources")
    if not isinstance(sources, dict):
        sources = {}
        state["sources"] = sources
    entry = sources.get(name)
    if not isinstance(entry, dict):
        entry = {}
        sources[name] = entry
    return entry


def _id_matches(full, given):
    if not isinstance(full, str) or not isinstance(given, str) or not given:
        return False
    return full == given or (len(given) >= 4 and full.startswith(given))


def _entry_matches(entry, target):
    return any(
        _id_matches(entry.get(key), target)
        for key in ("snapshot", "staged_snapshot", "good_snapshot")
    )


def _promoted(entry):
    return (
        entry.get("save_ok") is True
        and entry.get("read_ok") is True
        and entry.get("check_ok") is True
        and isinstance(entry.get("snapshot"), str)
        and bool(entry.get("snapshot"))
        and entry.get("snapshot") == entry.get("good_snapshot")
        and isinstance(entry.get("good_at"), str)
        and bool(entry.get("good_at"))
        and not entry.get("staged_snapshot")
    )


def _parse_snapshot_id(text):
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(message, dict)
            and message.get("message_type") == "summary"
            and isinstance(message.get("snapshot_id"), str)
            and _HEX_ID.fullmatch(message["snapshot_id"])
        ):
            return message["snapshot_id"]
    match = _SNAPSHOT_ID.search(text or "")
    return match.group(1) if match else None


def _init(cfg, args):
    if args:
        raise Error(64, "init takes no arguments", "run: backup init")
    creds = settings.credentials(cfg)
    if settings.repo_state(cfg.get("repo")) == "existing":
        raise Error(
            2,
            "the repository path is not empty or is not a folder",
            "choose a new empty folder for a new repository, or use the existing repository without init",
        )
    proc = _run_restic(creds, ["init"], "initializing the repository")
    if proc.returncode == 0:
        return {"command": "init", "ok": True}
    lower = _stderr_text(proc.stderr).lower()
    if proc.returncode == 12:
        raise Error(
            78,
            "initializing the repository: the repository password was refused",
            "check password_file and repo_env",
        )
    if "already exists" in lower or "already initialized" in lower:
        raise Error(
            2,
            "the repository is already initialized",
            "use the existing repository or choose a new one",
        )
    if _UNREACHABLE.search(lower):
        raise Error(
            69,
            "initializing the repository failed: the repository could not be reached",
            "check the network and the repo address, then retry",
        )
    raise Error(
        69,
        f"initializing the repository failed (restic exit {proc.returncode})",
        "check the repo address and that the target can be written",
    )


def _unlock(cfg, args):
    if args:
        raise Error(64, "unlock takes no arguments", "run: backup unlock")
    creds = settings.credentials(cfg)
    proc = _run_restic(creds, ["unlock"], "unlocking the repository")
    if proc.returncode != 0:
        raise _restic_failure(
            proc.returncode, proc.stderr, "unlocking the repository failed"
        )
    return {"command": "unlock", "ok": True}


def _save(cfg, args, state, commit):
    if len(args) != 1:
        raise Error(64, "save needs a source name", "run: backup save NAME")
    name = args[0]
    _known_source(cfg, name)
    config_path = cfg.get("_config")
    if not isinstance(config_path, str) or not config_path:
        raise Error(78, "the config path is missing", "run backup with --config PATH")
    entry = _entry(state, name)
    entry.update(
        {
            "save_at": stamp(),
            "save_ok": False,
            "read_ok": False,
            "snapshot": None,
            "staged_snapshot": None,
            "check_ok": False,
        }
    )
    commit()
    creds = settings.credentials(cfg)
    env = _env(creds)
    read_cmd = _read_command(cfg, name)
    restic_cmd = [
        "restic",
        "backup",
        "--json",
        "--stdin",
        "--stdin-filename",
        _stdin_filename(name),
        "--tag",
        f"staging:{name}",
    ]
    read = None
    restic = None
    try:
        try:
            read = subprocess.Popen(
                read_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            raise Error(
                1,
                f"starting the reader for {name} failed",
                "check the backup program and the config path",
            ) from None
        try:
            restic = subprocess.Popen(
                restic_cmd,
                stdin=read.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
        except OSError:
            read.stdout.close()
            read.kill()
            read.wait()
            raise Error(
                78,
                "restic is not installed or not on PATH",
                "install restic and make sure it is on PATH",
            ) from None
        read.stdout.close()
        restic_out, restic_err = restic.communicate()
        read_rc = read.wait()
    finally:
        if read is not None and read.poll() is None:
            read.kill()
            read.wait()
        if restic is not None and restic.poll() is None:
            restic.kill()
            restic.wait()
    restic_text = restic_out.decode("utf-8", "replace")
    sid = _parse_snapshot_id(restic_text)
    finished = stamp()
    if restic.returncode != 0:
        entry.update(
            {
                "save_at": finished,
                "save_ok": False,
                "read_ok": read_rc == 0,
                "snapshot": sid,
                "staged_snapshot": None,
                "check_ok": False,
            }
        )
        commit()
        raise _restic_failure(
            restic.returncode,
            restic_err,
            f"saving {name} failed",
        )
    if read_rc != 0:
        entry.update(
            {
                "save_at": finished,
                "save_ok": False,
                "read_ok": False,
                "snapshot": sid,
                "staged_snapshot": None,
                "check_ok": False,
            }
        )
        commit()
        raise Error(
            1,
            f"reading {name} failed (exit {read_rc})",
            "fix the source so every file can be read, then run backup save again",
        )
    if not sid:
        entry.update(
            {
                "save_at": finished,
                "save_ok": False,
                "read_ok": True,
                "snapshot": None,
                "staged_snapshot": None,
                "check_ok": False,
            }
        )
        commit()
        raise Error(
            1,
            f"saving {name} did not report a snapshot id",
            "check the restic output, then run backup save again",
        )
    entry.update(
        {
            "save_at": finished,
            "save_ok": True,
            "read_ok": True,
            "snapshot": sid,
            "staged_snapshot": sid,
            "staged_at": finished,
            "check_ok": False,
        }
    )
    commit()
    return {
        "command": "save",
        "ok": True,
        "source": name,
        "snapshot": sid,
        "tag": f"staging:{name}",
        "save_at": finished,
    }


def _parse_tag_id(text):
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(message, dict)
            and message.get("message_type") == "changed"
            and isinstance(message.get("new_snapshot_id"), str)
            and _HEX_ID.fullmatch(message["new_snapshot_id"])
        ):
            return message["new_snapshot_id"]
    return None


def _promote(creds, entry, name, sid, now):
    if not isinstance(sid, str) or not _HEX_ID.fullmatch(sid):
        return Error(
            1,
            f"promoting the snapshot for {name} failed: the snapshot id is invalid",
            "run backup save for the source again",
        )
    proc = _run_restic(
        creds,
        ["tag", "--json", "--add", f"good:{name}", "--remove", f"staging:{name}", sid],
        f"promoting snapshot {sid} for {name}",
    )
    if proc.returncode != 0:
        return _restic_failure(
            proc.returncode,
            proc.stderr,
            f"promoting snapshot {sid} for {name} failed",
        )
    new_id = _parse_tag_id(_stderr_text(proc.stdout))
    if not new_id:
        return Error(
            1,
            f"promoting snapshot {sid} for {name} failed: no new snapshot id was reported",
            "run backup save and backup check again",
        )
    entry.update(
        {
            "good_at": now,
            "good_snapshot": new_id,
            "snapshot": new_id,
            "promoted_at": now,
            "check_at": now,
            "check_ok": True,
            "staged_snapshot": None,
        }
    )
    return None


def _mark_check_failed(state, target, now):
    sources = state.get("sources")
    if not isinstance(sources, dict):
        return False
    changed = False
    for entry in sources.values():
        if not isinstance(entry, dict):
            continue
        if target == "all" or _entry_matches(entry, target):
            entry["check_at"] = now
            entry["check_ok"] = False
            changed = True
    return changed


def _check_all(creds, state, commit, now):
    sources = state.get("sources")
    if not isinstance(sources, dict):
        return {"command": "check", "ok": True, "target": "all", "promoted": []}
    promoted = []
    failures = []
    dirty = False
    for name, entry in sources.items():
        if not isinstance(entry, dict):
            continue
        staged = entry.get("staged_snapshot")
        valid_stage = (
            isinstance(staged, str)
            and bool(staged)
            and _HEX_ID.fullmatch(staged) is not None
            and entry.get("save_ok") is True
            and entry.get("read_ok") is True
            and entry.get("snapshot") == staged
        )
        if valid_stage:
            dirty = True
            error = _promote(creds, entry, name, staged, now)
            if error is None:
                promoted.append({"source": name, "snapshot": entry["good_snapshot"]})
            else:
                entry["check_at"] = now
                entry["check_ok"] = False
                failures.append((name, error))
        elif (
            entry.get("save_ok") is True
            and entry.get("read_ok") is True
            and isinstance(entry.get("snapshot"), str)
            and bool(entry.get("snapshot"))
            and entry.get("snapshot") == entry.get("good_snapshot")
            and not staged
        ):
            entry["check_at"] = now
            entry["check_ok"] = True
            dirty = True
        elif (entry.get("staged_snapshot") or entry.get("save_ok") is True) and entry.get(
            "check_ok"
        ) is not False:
            entry["check_ok"] = False
            dirty = True
    if dirty:
        commit()
    if failures:
        first = failures[0][1]
        detail = "; ".join(f"{name}: {error.detail}" for name, error in failures)
        raise Error(first.code, detail, first.action)
    return {"command": "check", "ok": True, "target": "all", "promoted": promoted}


def _check_one(creds, state, commit, now, target):
    sources = state.get("sources")
    if not isinstance(sources, dict):
        sources = {}
    candidate = None
    good_match = None
    any_match = None
    for name, entry in sources.items():
        if not isinstance(entry, dict):
            continue
        staged = entry.get("staged_snapshot")
        snapshot = entry.get("snapshot")
        good = entry.get("good_snapshot")
        if (
            isinstance(staged, str)
            and staged
            and _HEX_ID.fullmatch(staged) is not None
            and _id_matches(staged, target)
            and entry.get("save_ok") is True
            and entry.get("read_ok") is True
            and snapshot == staged
        ):
            candidate = (name, entry, staged)
            break
        if good_match is None and isinstance(good, str) and good and _id_matches(good, target):
            good_match = (name, entry)
        if any_match is None and (
            (isinstance(snapshot, str) and snapshot and _id_matches(snapshot, target))
            or (isinstance(staged, str) and staged and _id_matches(staged, target))
            or (isinstance(good, str) and good and _id_matches(good, target))
        ):
            any_match = (name, entry)
    if candidate is not None:
        name, entry, sid = candidate
        error = _promote(creds, entry, name, sid, now)
        if error is not None:
            entry["check_at"] = now
            entry["check_ok"] = False
            commit()
            raise error
        commit()
        return {
            "command": "check",
            "ok": True,
            "target": target,
            "source": name,
            "promoted": [{"source": name, "snapshot": entry["good_snapshot"]}],
        }
    if good_match is not None:
        name, entry = good_match
        sid = entry["good_snapshot"]
        if (
            entry.get("save_ok") is True
            and entry.get("read_ok") is True
            and entry.get("snapshot") == sid
            and not entry.get("staged_snapshot")
        ):
            entry["check_at"] = now
            entry["check_ok"] = True
            commit()
            return {
                "command": "check",
                "ok": True,
                "target": target,
                "source": name,
                "promoted": [],
            }
        entry["check_at"] = now
        entry["check_ok"] = False
        commit()
        raise Error(
            1,
            f"snapshot {target} was not promoted: the latest run for {name} is not a good copy",
            "fix the failure, then run backup save and backup check again",
        )
    if any_match is not None:
        name, entry = any_match
        entry["check_at"] = now
        entry["check_ok"] = False
        commit()
        raise Error(
            1,
            f"snapshot {target} was not promoted: {name} has no complete read and save proof",
            "fix the failure, then run backup save again",
        )
    raise Error(
        1,
        f"snapshot {target} was not promoted: no save proof was found",
        "run backup save for the source, then backup check all",
    )


def _check(cfg, args, state, commit):
    if len(args) != 1:
        raise Error(64, "check needs a snapshot id or all", "run: backup check ID|all")
    target = args[0]
    if not isinstance(target, str) or not target or (
        target != "all" and not _HEX_ID.fullmatch(target)
    ):
        raise Error(64, "check needs a snapshot id or all", "run: backup check ID|all")
    creds = settings.credentials(cfg)
    proc = _run_restic(creds, ["check", "--read-data"], "checking the repository")
    now = stamp()
    if proc.returncode != 0:
        if _mark_check_failed(state, target, now):
            commit()
        raise _restic_failure(
            proc.returncode, proc.stderr, "checking the repository failed"
        )
    if target == "all":
        return _check_all(creds, state, commit, now)
    return _check_one(creds, state, commit, now, target)


def _forget(cfg, args, state, commit):
    if len(args) != 1:
        raise Error(64, "forget needs a source name", "run: backup forget NAME")
    name = args[0]
    _known_source(cfg, name)
    entry = _lookup(state, name)
    if not entry or not _promoted(entry):
        raise Error(
            2,
            f"refusing to forget snapshots for {name}: the latest run was not promoted to a good copy",
            "fix the failure and run backup save and backup check for this source first",
        )
    creds = settings.credentials(cfg)
    retention = cfg["retention"]
    daily = retention["daily"]
    weekly = retention["weekly"]
    monthly = retention["monthly"]
    cmd = [
        "forget",
        "--tag",
        f"good:{name}",
        "--keep-last",
        "1",
        "--keep-daily",
        str(daily),
        "--keep-weekly",
        str(weekly),
        "--keep-monthly",
        str(monthly),
        "--prune",
    ]
    proc = _run_restic(creds, cmd, f"forgetting old snapshots for {name}")
    if proc.returncode != 0:
        raise _restic_failure(
            proc.returncode,
            proc.stderr,
            f"forgetting old snapshots for {name} failed",
        )
    finished = stamp()
    entry["forget_at"] = finished
    commit()
    return {
        "command": "forget",
        "ok": True,
        "source": name,
        "retention": {"daily": daily, "weekly": weekly, "monthly": monthly},
        "forget_at": finished,
    }


def _snapshot_key(value):
    if isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            return (1, moment.timestamp(), value)
        except ValueError:
            return (0, 0.0, value)
    return (0, 0.0, "")


def _latest_good(creds, name):
    proc = _run_restic(
        creds,
        ["snapshots", "--json", "--tag", f"good:{name}"],
        f"listing good snapshots for {name}",
    )
    if proc.returncode != 0:
        raise _restic_failure(
            proc.returncode,
            proc.stderr,
            f"listing good snapshots for {name} failed",
        )
    text = proc.stdout.decode("utf-8", "replace")
    try:
        snapshots = json.loads(text or "[]")
    except ValueError:
        raise Error(
            1,
            f"listing good snapshots for {name} returned invalid JSON",
            "check restic output, then retry",
        ) from None
    if not isinstance(snapshots, list):
        raise Error(
            1,
            f"listing good snapshots for {name} returned an unexpected value",
            "check restic output, then retry",
        )
    best = None
    for item in snapshots:
        if not isinstance(item, dict):
            continue
        sid = item.get("id")
        if not isinstance(sid, str) or not _HEX_ID.fullmatch(sid):
            continue
        key = _snapshot_key(item.get("time"))
        if best is None or key > best[0]:
            best = (key, sid)
    if best is None:
        raise Error(
            1,
            f"no good snapshot exists for {name}",
            "run backup save and backup check for this source first",
        )
    return best[1]


def _restore(cfg, args, state, commit):
    if len(args) != 4:
        raise Error(
            64,
            "restore needs NAME, SNAPSHOT, PATH and TARGET",
            "run: backup restore NAME ID|latest PATH TARGET",
        )
    name, selector, path, target = args
    _known_source(cfg, name)
    if not isinstance(selector, str) or not selector:
        raise Error(
            64,
            "restore needs a snapshot id or latest",
            "run: backup restore NAME ID|latest PATH TARGET",
        )
    if selector != "latest" and not _HEX_ID.fullmatch(selector):
        raise Error(
            64,
            "restore needs a snapshot id of hex digits or latest",
            "run: backup restore NAME ID|latest PATH TARGET",
        )
    creds = settings.credentials(cfg)
    sid = _latest_good(creds, name) if selector == "latest" else selector.lower()
    env = _env(creds)
    errfile = tempfile.TemporaryFile()
    try:
        try:
            proc = subprocess.Popen(
                ["restic", "dump", sid, _dump_path(name)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=errfile,
                env=env,
            )
        except OSError:
            raise Error(
                78,
                "restic is not installed or not on PATH",
                "install restic and make sure it is on PATH",
            ) from None
        extract_error = None
        killed = False
        try:
            collect.extract(proc.stdout, path, target)
        except BaseException as exc:
            extract_error = exc
            if proc.poll() is None:
                proc.kill()
                killed = True
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
            proc.wait()
            errfile.seek(0)
            err_text = errfile.read(4096).decode("utf-8", "replace")
    finally:
        errfile.close()
    if extract_error is not None:
        if isinstance(extract_error, Error) and extract_error.code == 2:
            raise extract_error
        if (
            not killed
            and proc.returncode > 0
            and (not isinstance(extract_error, Error) or extract_error.code == 1)
        ):
            raise _restic_failure(
                proc.returncode, err_text, f"restoring {name} failed"
            )
        if isinstance(extract_error, Error) and extract_error.code == 77:
            raise Error(
                77,
                f"restoring {name} failed: the backup archive contains an unsafe entry",
                "check the snapshot or restore another snapshot",
            ) from None
        if isinstance(extract_error, Error) and extract_error.code == 1:
            raise Error(
                1,
                f"restoring {name} failed: the archive or target could not be restored",
                "check the snapshot, the path and the restore target, then try again",
            ) from None
        raise extract_error
    if proc.returncode > 0:
        raise _restic_failure(
            proc.returncode, err_text, f"restoring {name} failed"
        )
    if proc.returncode != 0:
        raise Error(
            1,
            f"restoring {name} failed",
            "check the restic output and retry",
        )
    finished = stamp()
    entry = _entry(state, name)
    entry["restore_at"] = finished
    commit()
    return {
        "command": "restore",
        "ok": True,
        "source": name,
        "snapshot": sid,
        "path": path,
        "target": target,
        "restore_at": finished,
    }


def execute(cfg, command, args, state, commit):
    if command == "init":
        return _init(cfg, args)
    if command == "unlock":
        return _unlock(cfg, args)
    if command == "save":
        return _save(cfg, args, state, commit)
    if command == "check":
        return _check(cfg, args, state, commit)
    if command == "forget":
        return _forget(cfg, args, state, commit)
    if command == "restore":
        return _restore(cfg, args, state, commit)
    raise Error(64, f"unknown storage command: {command}", "see backup --help")
