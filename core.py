import os
import secrets
import stat
from datetime import datetime, timezone
from pathlib import Path


class Error(Exception):
    def __init__(self, code, detail, action):
        self.code, self.detail, self.action = code, detail, action
        super().__init__(f"backup: {detail}; {action}")


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def atomic(path, data, public=False):
    path = Path(path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    tmp = '.backup-' + secrets.token_hex(12)
    try:
        parent = os.fstat(directory)
        if parent.st_uid not in (0, os.getuid()) or parent.st_mode & 0o022:
            raise Error(77, 'unsafe output folder: ownership or permissions', 'use a protected folder')
        try:
            old = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(old.st_mode):
                raise Error(77, 'unsafe output: not a regular file', 'choose a regular file')
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                if public:
                    os.fchmod(fd, 0o644)
                os.fsync(fd)
            os.replace(tmp, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            os.unlink(tmp, dir_fd=directory)
            raise
        os.fsync(directory)
    finally:
        os.close(directory)
