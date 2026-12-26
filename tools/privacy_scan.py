#!/usr/bin/env python3
import argparse
import ipaddress
import os
import re
import subprocess
import sys
from pathlib import Path

SKIP_DIRS = {".git", "__pycache__"}
SKIP_SUFFIXES = (".pyc", ".pyo")
SKIP_FILES = {".DS_Store"}

_DOC_NETS = (
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("2001:db8::/32"),
)
_LOOPBACK4 = ipaddress.ip_network("127.0.0.0/8")
_ZERO4 = ipaddress.ip_address("0.0.0.0")
_BROADCAST4 = ipaddress.ip_address("255.255.255.255")
_LOOPBACK6 = ipaddress.ip_address("::1")
_ZERO6 = ipaddress.ip_address("::")

_PLACEHOLDER_USERS = {
    "example",
    "user",
    "username",
    "you",
    "public",
    "shared",
}

_ALLOWED_HOSTS = {
    "example.com",
    "example.net",
    "example.org",
    "localhost",
    "github.com",
}

_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_IPV4 = re.compile(rf"(?<![\w.]){_OCTET}(?:\.{_OCTET}){{3}}(?![\w.])")
_IPV6 = re.compile(
    r"(?<![0-9A-Za-z:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![0-9A-Za-z:])"
)
_MAC_COLON = re.compile(
    r"(?<![0-9A-Fa-f:.-])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:.-])"
)
_MAC_DOTTED = re.compile(
    r"(?<![0-9A-Fa-f:.-])(?:[0-9A-Fa-f]{4}\.){2}[0-9A-Fa-f]{4}(?![0-9A-Fa-f:.-])"
)
_HOME = re.compile(r"(?<![\w.-])/(?:Users|home)/([A-Za-z0-9._-]+)")
_WIN_HOME = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]Users[\\/]([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_ROOT_HOME = re.compile(r"(?<![\w.-])/root(?=/|$|\s)")
_AT = re.compile(
    r"(?<![\w.+-])([A-Za-z0-9._%+-]+)@(\[[0-9A-Fa-f:]+\]|"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*)"
)


class ScanError(Exception):
    pass


def _allowed_ip(text):
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False
    if ip.version == 4:
        if ip in _LOOPBACK4 or ip in (_ZERO4, _BROADCAST4):
            return True
    else:
        if ip in (_LOOPBACK6, _ZERO6):
            return True
    return any(ip.version == net.version and ip in net for net in _DOC_NETS)


def _allowed_mac(text):
    digits = re.sub(r"[^0-9A-Fa-f]", "", text).lower()
    return len(digits) == 12 and digits.startswith("00005e0053")


def _allowed_home_name(name):
    return name.casefold() in _PLACEHOLDER_USERS


def _allowed_host(host):
    raw = host.strip("[]").casefold().rstrip(".")
    try:
        ipaddress.ip_address(raw)
        return _allowed_ip(raw)
    except ValueError:
        pass
    if raw == "localhost" or raw.endswith(".localhost"):
        return True
    if raw in _ALLOWED_HOSTS:
        return True
    for domain in ("example.com", "example.net", "example.org"):
        if raw.endswith("." + domain):
            return True
    return raw.endswith((".example", ".invalid", ".test"))


_VERSION_TAG = re.compile(r"(?i)^v\d+(?:\.\d+)*$")
_ACTION_PREFIX = re.compile(r"^\s*(?:-\s*)?uses:\s+[\w.-]+/(?:[\w.-]+/)*$")
_COMMIT_ID = re.compile(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?")


def _allowed_at(match):
    host = match.group(2)
    if _VERSION_TAG.fullmatch(host):
        return True
    if _COMMIT_ID.fullmatch(host) and _ACTION_PREFIX.fullmatch(match.string[:match.start()]):
        return True
    return _allowed_host(host)


def _line_kinds(line):
    kinds = []
    for match in _IPV4.finditer(line):
        if not _allowed_ip(match.group(0)):
            kinds.append("ip address")
            break
    for match in _IPV6.finditer(line):
        try:
            ipaddress.IPv6Address(match.group())
        except ValueError:
            continue
        if not _allowed_ip(match.group()):
            kinds.append("ip address")
            break
    for pattern in (_MAC_COLON, _MAC_DOTTED):
        if any(not _allowed_mac(m.group(0)) for m in pattern.finditer(line)):
            kinds.append("mac address")
            break
    if any(not _allowed_home_name(m.group(1)) for m in _HOME.finditer(line)):
        kinds.append("home path")
    if any(not _allowed_home_name(m.group(1)) for m in _WIN_HOME.finditer(line)):
        kinds.append("home path")
    if _ROOT_HOME.search(line):
        kinds.append("home path")
    if any(not _allowed_at(m) for m in _AT.finditer(line)):
        kinds.append("address")
    return kinds


def _decode(data):
    if b"\x00" in data[:8192]:
        return None
    return data.decode("utf-8", "replace")


def scan_text(text, location, seen=None, commit=None):
    findings = []
    for number, line in enumerate(text.splitlines(), 1):
        for kind in _line_kinds(line):
            key = (location, number, kind)
            if seen is not None:
                if key in seen:
                    continue
                seen.add(key)
            findings.append((location, number, kind, commit))
    return findings


def _display_path(path, base):
    try:
        return Path(path).resolve().relative_to(Path(base).resolve()).as_posix()
    except ValueError:
        return str(path)


def _skip_name(name):
    return name in SKIP_FILES or name.endswith(SKIP_SUFFIXES)


def _git_files(directory):
    result = subprocess.run(
        [
            "git",
            "-C",
            str(directory),
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        return None
    files = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8", "surrogateescape")
        file = directory / rel
        if file.is_file() and not _skip_name(file.name):
            files.append(file)
    return files


def scan_worktree(paths, base):
    findings = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            files = _git_files(path)
            if files is None:
                files = []
                for dirpath, dirnames, filenames in os.walk(path):
                    dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
                    for name in sorted(filenames):
                        if not _skip_name(name):
                            files.append(Path(dirpath) / name)
        elif path.is_file():
            files = [path]
        else:
            raise ScanError(f"no such path: {raw}")
        for file in files:
            try:
                data = file.read_bytes()
            except OSError as exc:
                raise ScanError(f"cannot read {file}: {exc.strerror or exc}")
            text = _decode(data)
            if text is None:
                continue
            location = _display_path(file, base)
            findings.extend(scan_text(text, location))
    return findings


def _git(args, cwd):
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        raise ScanError("git " + " ".join(args[:2]) + " failed")
    return result.stdout


def _commit_list(spec, all_refs, cwd):
    if all_refs:
        args = ["rev-list", "--all"]
    elif spec:
        args = ["rev-list", spec]
    else:
        raise ScanError("give --commits RANGE or --all")
    out = _git(args, cwd).decode("utf-8", "replace")
    return [item for item in out.splitlines() if item]


def scan_commits(spec, all_refs, cwd):
    findings = []
    seen = set()
    for commit in reversed(_commit_list(spec, all_refs, cwd)):
        listing = _git(["ls-tree", "-r", "-z", commit], cwd)
        for record in listing.split(b"\0"):
            if not record:
                continue
            meta, _, raw_path = record.partition(b"\t")
            fields = meta.decode("ascii", "replace").split()
            if len(fields) != 3 or fields[1] != "blob":
                continue
            oid = fields[2]
            parts = raw_path.decode("utf-8", "replace").split("/")
            if any(part in SKIP_DIRS for part in parts) or _skip_name(parts[-1]):
                continue
            data = _git(["cat-file", "blob", oid], cwd)
            text = _decode(data)
            if text is None:
                continue
            location = raw_path.decode("utf-8", "replace")
            findings.extend(scan_text(text, location, seen=seen, commit=commit))
    return findings


def _print(findings):
    for path, line in dict.fromkeys((path, line) for path, line, _, _ in findings):
        print(f"{path}:{line}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Scan files or pushed commits for private-looking data."
    )
    parser.add_argument(
        "--commits",
        metavar="RANGE",
        help="scan commits in A..B, or every commit reachable from REV",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="scan every commit reachable from any ref",
    )
    parser.add_argument("paths", nargs="*", help="files or folders to scan")
    args = parser.parse_args(argv)
    if args.all and args.commits:
        parser.error("use either --commits or --all")
    if (args.all or args.commits) and args.paths:
        parser.error("commit scan and paths cannot be combined")
    try:
        if args.all or args.commits:
            findings = scan_commits(args.commits, args.all, os.getcwd())
        else:
            paths = args.paths or ["."]
            findings = scan_worktree(paths, os.getcwd())
    except ScanError as exc:
        print(f"privacy: {exc}", file=sys.stderr)
        return 2
    if findings:
        _print(findings)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
