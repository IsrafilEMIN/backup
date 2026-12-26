from __future__ import annotations

import json
import os
import re
import secrets
import stat
import subprocess
import sys

from core import Error, stamp
from reports import DEFAULT_DATA_DIR, DEFAULT_LATE_AFTER, DEFAULT_LOG_DAYS, DEFAULT_STATUS

__all__ = ["load", "credentials", "setup", "repo_state"]

_SETTINGS = 78
_REFUSED = 2
_FAILED = 1
_UNSAFE = 77

DEFAULT_RETENTION = {"daily": 14, "weekly": 8, "monthly": 12}
DEFAULT_WAKE_LIMIT = 120

_TOP_LEVEL = {
    "repo",
    "password_file",
    "repo_env",
    "sources",
    "retention",
    "wake_cmd",
    "wake_address",
    "wake_limit",
    "sleep_cmd",
    "late_after",
    "status_file",
    "data_dir",
    "alert",
    "log_days",
}
_SOURCE_KEYS = {"name", "path", "source_cmd", "sqlite", "exclude"}
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_DURATION = re.compile(r"^([0-9]+)([smhdw]?)$")
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_PORT = re.compile(r"^[0-9]{1,5}$")
_HOST = re.compile(r"^[A-Za-z0-9_.-]+$")
_IPV6 = re.compile(r"^\[[0-9A-Fa-f:.]+\]$")
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_UNSAFE_ENV = frozenset({
    "PATH",
    "HOME",
    "TMPDIR",
    "TMP",
    "TEMP",
    "SHELL",
    "ENV",
    "BASH_ENV",
    "SHELLOPTS",
    "BASHOPTS",
    "IFS",
    "CDPATH",
    "ZDOTDIR",
    "PROMPT_COMMAND",
    "PS4",
    "GCONV_PATH",
    "LOCPATH",
    "NLSPATH",
    "HOSTALIASES",
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
    "SSH_ASKPASS",
    "SSH_ASKPASS_REQUIRE",
    "GIT_SSH",
    "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
})
_UNSAFE_PREFIXES = (
    "RESTIC_",
    "LD_",
    "DYLD_",
    "PYTHON",
    "PERL",
    "RUBY",
    "NODE_",
    "SSH_ASKPASS",
    "GIT_SSH",
    "BASH_FUNC_",
)


class _Duplicate(Exception):
    def __init__(self, key):
        self.key = key


class _BadJSON(Exception):
    pass


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise _Duplicate(key)
        out[key] = value
    return out


def _reject_constant(_text):
    raise _BadJSON()


def _fail(detail, action="correct the named setting"):
    raise Error(_SETTINGS, detail, action)


def _clean(value):
    return isinstance(value, str) and "\x00" not in value and "\n" not in value and "\r" not in value


def _path(value, base, field):
    if not isinstance(value, str) or not value.strip():
        _fail(f'"{field}" must be a non-empty path string')
    if not _clean(value):
        _fail(f'"{field}" must be a path without control characters')
    expanded = os.path.expanduser(value)
    if not os.path.isabs(expanded):
        expanded = os.path.join(base, expanded)
    return os.path.normpath(os.path.abspath(expanded))


def _repo(value, base):
    if not isinstance(value, str) or not value.strip():
        _fail('"repo" must be a non-empty repository path or URL')
    if not _clean(value):
        _fail('"repo" must not contain control characters')
    if value[:6].lower() == "local:":
        rest = value[6:]
        if not rest:
            _fail('"repo" has an empty local folder after "local:"')
        if rest.startswith(("~", "/")):
            return os.path.normpath(os.path.abspath(os.path.expanduser(rest)))
        return os.path.normpath(os.path.abspath(os.path.join(base, rest)))
    if _SCHEME.match(value):
        return value
    expanded = os.path.expanduser(value)
    if not os.path.isabs(expanded):
        expanded = os.path.join(base, expanded)
    return os.path.normpath(os.path.abspath(expanded))


def _duration(value):
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, int):
        if value < 0:
            raise ValueError
        return value
    if isinstance(value, str):
        match = _DURATION.fullmatch(value)
        if match:
            return int(match.group(1)) * _UNITS[match.group(2)]
    raise ValueError


def _duration_field(value, field, positive=False):
    try:
        seconds = _duration(value)
    except ValueError:
        _fail(f'"{field}" must be a duration in seconds, for example 120, "120s", "2m" or "48h"')
    if positive and seconds <= 0:
        _fail(f'"{field}" must be greater than zero')
    return seconds


def _command(value, field, optional=False):
    if value is None and optional:
        return None
    if not isinstance(value, list) or not value:
        _fail(f'"{field}" must be a non-empty list of strings (argv array, not a shell string)')
    for index, arg in enumerate(value):
        if not isinstance(arg, str):
            _fail(f'"{field}" must be a non-empty list of strings (argv array, not a shell string)')
        if "\x00" in arg:
            _fail(f'"{field}" must not contain control characters')
        if index == 0 and not arg:
            _fail(f'"{field}" must start with a program name')
    return list(value)


def _wake_address(value):
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        _fail('"wake_address" must be "host:port"')
    if "/" in value or "@" in value:
        _fail('"wake_address" must be "host:port"')
    if value.startswith("["):
        end = value.find("]")
        if end < 0 or end + 2 > len(value) or value[end + 1] != ":":
            _fail('"wake_address" must be "host:port"')
        host = value[: end + 1]
        port = value[end + 2 :]
        if not _IPV6.fullmatch(host) or ":" not in host:
            _fail('"wake_address" must be "host:port" with a bracketed IPv6 host')
    else:
        if value.count(":") != 1:
            _fail('"wake_address" must be "host:port"')
        host, port = value.split(":")
        if not host or not _HOST.fullmatch(host) or not host.strip(".-"):
            _fail('"wake_address" must be "host:port"')
    if not _PORT.fullmatch(port):
        _fail('"wake_address" port must be a whole number from 1 to 65535')
    if not 1 <= int(port) <= 65535:
        _fail('"wake_address" port must be a whole number from 1 to 65535')
    return value


def _retention(value):
    if not isinstance(value, dict):
        _fail('"retention" must be an object with daily, weekly and monthly counts')
    out = dict(DEFAULT_RETENTION)
    for key, count in value.items():
        if key not in out:
            _fail(f'unknown retention setting "{key}"')
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            _fail(f'"retention.{key}" must be a whole number of snapshots')
        out[key] = count
    if sum(out.values()) <= 0:
        _fail('"retention" must keep at least one snapshot')
    return out


def _string_list(value, field):
    if value is None:
        return []
    if not isinstance(value, list):
        _fail(f'"{field}" must be a list of strings')
    for item in value:
        if not isinstance(item, str) or not item:
            _fail(f'"{field}" must be a list of non-empty strings')
    return list(value)


def _sources(value, base):
    if not isinstance(value, list) or not value:
        _fail('"sources" must be a non-empty list of sources')
    out = {}
    for index, item in enumerate(value):
        where = f"sources[{index}]"
        if not isinstance(item, dict):
            _fail(f'"{where}" must be an object')
        for key in item:
            if key not in _SOURCE_KEYS:
                _fail(f'unknown setting "{where}.{key}"')
        name = item.get("name")
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            _fail(f'"{where}.name" must be a name of letters, digits, ".", "_" or "-"')
        if name in out:
            _fail(f'duplicate source name "{name}" in "sources"')
        has_path = item.get("path") is not None
        has_cmd = item.get("source_cmd") is not None
        if has_path == has_cmd:
            _fail(f'"{where}" ({name}) needs exactly one of "path" or "source_cmd"')
        source = {"name": name}
        if has_path:
            source["path"] = _path(item["path"], base, f"{where}.path")
        else:
            source["source_cmd"] = _command(item["source_cmd"], f"{where}.source_cmd")
        source["sqlite"] = _string_list(item.get("sqlite"), f"{where}.sqlite")
        source["exclude"] = _string_list(item.get("exclude"), f"{where}.exclude")
        if not has_path and source["sqlite"]:
            _fail(f'"{where}.sqlite" cannot be used with "source_cmd" for source "{name}"', "remove sqlite from that source or give it a path")
        out[name] = source
    return out


def _validate(data, full, base):
    for key in data:
        if key not in _TOP_LEVEL:
            _fail(f'unknown setting "{key}"')
    for key in ("repo", "password_file", "sources"):
        if key not in data:
            _fail(f'missing setting "{key}"')
    cfg = {"_config": full}
    cfg["repo"] = _repo(data["repo"], base)
    cfg["password_file"] = _path(data["password_file"], base, "password_file")
    repo_env = data.get("repo_env")
    cfg["repo_env"] = None if repo_env is None else _path(repo_env, base, "repo_env")
    cfg["sources"] = _sources(data["sources"], base)
    if "retention" in data:
        cfg["retention"] = _retention(data["retention"])
    else:
        cfg["retention"] = dict(DEFAULT_RETENTION)
    cfg["wake_cmd"] = _command(data.get("wake_cmd"), "wake_cmd", optional=True)
    address = data.get("wake_address")
    cfg["wake_address"] = None if address is None else _wake_address(address)
    if "wake_limit" in data:
        cfg["wake_limit"] = _duration_field(data["wake_limit"], "wake_limit", positive=True)
    else:
        cfg["wake_limit"] = _duration_field(DEFAULT_WAKE_LIMIT, "wake_limit", positive=True)
    cfg["sleep_cmd"] = _command(data.get("sleep_cmd"), "sleep_cmd", optional=True)
    if "late_after" in data:
        cfg["late_after"] = _duration_field(data["late_after"], "late_after", positive=True)
    else:
        cfg["late_after"] = int(DEFAULT_LATE_AFTER)
    if "status_file" in data:
        cfg["status_file"] = _path(data["status_file"], base, "status_file")
    else:
        cfg["status_file"] = os.path.abspath(DEFAULT_STATUS)
    if "data_dir" in data:
        cfg["data_dir"] = _path(data["data_dir"], base, "data_dir")
    else:
        cfg["data_dir"] = os.path.abspath(os.path.expanduser(DEFAULT_DATA_DIR))
    cfg["alert"] = _command(data.get("alert"), "alert", optional=True)
    log_days = data["log_days"] if "log_days" in data else DEFAULT_LOG_DAYS
    if isinstance(log_days, bool) or not isinstance(log_days, int) or log_days < 0:
        _fail('"log_days" must be a whole number of days')
    cfg["log_days"] = log_days
    return cfg


def load(path):
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str) or not path:
        raise Error(_SETTINGS, "the config path is missing", "pass --config <path>")
    full = os.path.abspath(os.path.expanduser(path))
    base = os.path.dirname(full)
    try:
        with open(full, "rb") as handle:
            raw = handle.read()
    except FileNotFoundError:
        raise Error(_SETTINGS, f"the config file is missing: {full}", "pass an existing config file with --config <path>") from None
    except IsADirectoryError:
        raise Error(_SETTINGS, f"the config file is a folder: {full}", "pass the path of a config file with --config <path>") from None
    except OSError:
        raise Error(_SETTINGS, f"the config file cannot be read: {full}", "check its permissions and path") from None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise Error(_SETTINGS, "the config file is not UTF-8 text", "save the config file as UTF-8 JSON") from None
    try:
        data = json.loads(text, object_pairs_hook=_pairs, parse_constant=_reject_constant)
    except _Duplicate as error:
        raise Error(_SETTINGS, f'duplicate setting "{error.key}"', "keep each setting once in the config file") from None
    except _BadJSON:
        raise Error(_SETTINGS, "the config file is not valid JSON (non-standard number)", "fix the JSON syntax") from None
    except json.JSONDecodeError as error:
        raise Error(_SETTINGS, f"the config file is not valid JSON (line {error.lineno}, column {error.colno})", "fix the JSON syntax; JSON syntax is valid YAML") from None
    if not isinstance(data, dict):
        raise Error(_SETTINGS, "the config file must contain one JSON object", "wrap the settings in { }")
    return _validate(data, full, base)


def _unsafe_acl(path):
    if sys.platform != "darwin":
        return False
    try:
        result = subprocess.run(
            ["/bin/ls", "-ldeb", path],
            capture_output=True,
            timeout=5,
            env={"LC_ALL": "C", "LANG": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        raise Error(_UNSAFE, "cannot check the secret ACL", "check access to the secret and its folder") from None
    if result.returncode or not result.stdout:
        raise Error(_UNSAFE, "cannot check the secret ACL", "check access to the secret and its folder")
    return any(b" deny " not in line or b" allow " in line for line in result.stdout.splitlines()[1:])


def _check_file_meta(info, label, field):
    if not stat.S_ISREG(info.st_mode):
        raise Error(_SETTINGS, f"the {label} file is not a regular file", f"set {field} to a regular file")
    if info.st_uid != os.getuid():
        raise Error(_UNSAFE, f"the {label} file is owned by another user", f"use a {label} file owned by the current user")
    if info.st_mode & 0o077:
        raise Error(_UNSAFE, f"the {label} file is readable or writable by others", f"make the {label} file owner-only (mode 600)")


def _check_secret_folder(parent, label, field):
    try:
        info = os.lstat(parent)
    except FileNotFoundError:
        raise Error(_SETTINGS, f"the {label} folder is missing", f"use an owner-only folder for {field}")
    except OSError:
        raise Error(_SETTINGS, f"the {label} folder cannot be read", f"check permissions on the folder for {field}")
    if not stat.S_ISDIR(info.st_mode):
        raise Error(_UNSAFE, f"the {label} folder is not a safe directory", f"use an owner-only folder (mode 700) for {field}, not a file or symlink")
    if info.st_uid != os.getuid():
        raise Error(_UNSAFE, f"the {label} folder is owned by another user", f"use an owner-only folder (mode 700) for {field}")
    if info.st_mode & 0o077:
        raise Error(_UNSAFE, f"the {label} folder is accessible by others", f"make the folder for {field} owner-only (mode 700)")
    if _unsafe_acl(parent):
        raise Error(_UNSAFE, f"the {label} folder has an unsafe ACL", f"remove ACL entries from the folder for {field} (macOS: chmod -N)")


def _check_secret_file(path, label, field):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        action = "run: backup setup" if label == "password" else f"create the file named by {field} or remove {field} from the config"
        raise Error(_SETTINGS, f"the {label} file is missing", action)
    except OSError:
        raise Error(_SETTINGS, f"the {label} file cannot be read", f"check permissions on the {label} file")
    _check_file_meta(info, label, field)
    _check_secret_folder(os.path.dirname(path) or ".", label, field)
    if _unsafe_acl(path):
        raise Error(_UNSAFE, f"the {label} file has an unsafe ACL", f"remove ACL entries from the {label} file (macOS: chmod -N)")


def _open_secret(path, label, field):
    _check_secret_file(path, label, field)
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        action = "run: backup setup" if label == "password" else f"create the file named by {field} or remove {field} from the config"
        raise Error(_SETTINGS, f"the {label} file is missing", action) from None
    except OSError:
        raise Error(_SETTINGS, f"the {label} file cannot be read", f"check permissions on the {label} file") from None
    try:
        _check_file_meta(os.fstat(fd), label, field)
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _check_password_file(path, empty_code=_SETTINGS):
    try:
        with _open_secret(path, "password", "password_file") as handle:
            content = handle.read(65536)
    except Error:
        raise
    except OSError:
        raise Error(_SETTINGS, "the password file cannot be read", "check permissions on the password file") from None
    if not content.strip():
        raise Error(empty_code, "the password file is empty", "write the repository password into it, or remove the file and run: backup setup")


def _unsafe_env_key(key):
    return key in _UNSAFE_ENV or key.startswith(_UNSAFE_PREFIXES)


def _parse_env_file(path):
    try:
        with _open_secret(path, "repo_env", "repo_env") as handle:
            raw = handle.read()
    except Error:
        raise
    except OSError:
        raise Error(_SETTINGS, "the repo_env file cannot be read", "check permissions on the repo_env file") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Error(_SETTINGS, "the repo_env file is not UTF-8 text", "save the repo_env file as UTF-8 KEY=value lines") from None
    env = {}
    for number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in raw_line:
            raise Error(_SETTINGS, f"repo_env line {number} is not KEY=value", "write one KEY=value per line in the repo_env file")
        key, value = raw_line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY.fullmatch(key):
            raise Error(_SETTINGS, f"repo_env line {number} has an invalid key name", "use letters, digits and _ in keys, starting with a letter or _")
        if _unsafe_env_key(key):
            raise Error(_SETTINGS, f'repo_env cannot set "{key}"', "remove that variable from the repo_env file; it could change how backup runs")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if not value:
            raise Error(_SETTINGS, f'repo_env line {number} has an empty value for "{key}"', "give that variable a value")
        if "\x00" in value:
            raise Error(_SETTINGS, f'repo_env line {number} has an invalid value for "{key}"', "remove NUL bytes from the repo_env file")
        if key in env:
            raise Error(_SETTINGS, f'repo_env repeats "{key}" on line {number}', "keep each key once in the repo_env file")
        env[key] = value
    return env


def _field(cfg, name):
    if not isinstance(cfg, dict):
        raise Error(_SETTINGS, "the settings are missing", "load the config with settings.load(path)")
    value = cfg.get(name)
    if not isinstance(value, str) or not value:
        raise Error(_SETTINGS, f'missing or invalid setting "{name}"', "load the config with settings.load(path) and correct the named setting")
    return value


def credentials(cfg):
    repo = _field(cfg, "repo")
    password_file = _field(cfg, "password_file")
    _check_password_file(password_file)
    env = {"RESTIC_REPOSITORY": repo, "RESTIC_PASSWORD_FILE": password_file}
    repo_env = cfg.get("repo_env")
    if repo_env is not None:
        if not isinstance(repo_env, str) or not repo_env:
            raise Error(_SETTINGS, 'invalid setting "repo_env"', "correct the named setting")
        env.update(_parse_env_file(repo_env))
    return env


def _local_repo_path(repo):
    if repo[:6].lower() == "local:":
        rest = repo[6:]
        return rest or None
    if _SCHEME.match(repo):
        return None
    return repo


def repo_state(repo):
    if not isinstance(repo, str) or not repo:
        raise Error(_SETTINGS, 'invalid setting "repo"', "correct the named setting")
    path = _local_repo_path(repo)
    if path is None:
        return "remote"
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "new"
    except OSError:
        return "existing"
    if not stat.S_ISDIR(info.st_mode):
        return "existing"
    try:
        with os.scandir(path) as entries:
            return "existing" if next(entries, None) is not None else "empty"
    except OSError:
        return "existing"


def _prepare_secret_folder(parent):
    if not os.path.lexists(parent):
        ancestor = os.path.dirname(parent)
        if ancestor and ancestor != parent and not os.path.lexists(ancestor):
            _prepare_secret_folder(ancestor)
        try:
            os.mkdir(parent, 0o700)
        except FileExistsError:
            pass
        except OSError:
            raise Error(_FAILED, "cannot create the password folder", "check permissions on the folder and its parents") from None
    _check_secret_folder(parent, "password", "password_file")


def _write_password(path, password):
    parent = os.path.dirname(path) or "."
    _prepare_secret_folder(parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise Error(_REFUSED, "the password file already exists", "check that file; setup never overwrites a password") from None
    except OSError:
        raise Error(_FAILED, "cannot create the password file", "check permissions on the password folder") from None
    data = (password + "\n").encode("ascii")
    try:
        try:
            os.fchmod(fd, 0o600)
            opened = os.fstat(fd)
            if (opened.st_uid != os.getuid() or not stat.S_ISREG(opened.st_mode)
                    or stat.S_IMODE(opened.st_mode) != 0o600):
                raise OSError
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            if fd >= 0:
                os.close(fd)
        info = os.lstat(path)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise OSError
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
        if _unsafe_acl(path):
            os.unlink(path)
            raise Error(_UNSAFE, "the password file has an unsafe ACL", "remove ACL entries from the password folder (macOS: chmod -N) and run setup again")
    except OSError:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise Error(_FAILED, "cannot write the password file", "check free space and permissions, then run setup again") from None


def setup(cfg):
    repo = _field(cfg, "repo")
    password_file = _field(cfg, "password_file")
    if os.path.lexists(password_file):
        _check_password_file(password_file, empty_code=_REFUSED)
        return {
            "created_password": False,
            "repo_state": repo_state(repo),
            "time": stamp(),
        }
    state = repo_state(repo)
    if state == "remote":
        raise Error(
            _REFUSED,
            "cannot create a password because the repository is remote and cannot be shown to be empty",
            "write the repository password into the configured password file first; setup creates a password only for a new empty local folder",
        )
    if state == "existing":
        raise Error(
            _REFUSED,
            "cannot create a password because the repository is not a new empty local folder",
            "write the repository password into the configured password file, or point repo at a new empty local folder",
        )
    _write_password(password_file, secrets.token_urlsafe(32))
    return {
        "created_password": True,
        "repo_state": state,
        "time": stamp(),
    }
