#!/usr/bin/env python3
import argparse
import gzip
import hashlib
import tarfile
from pathlib import Path

FILES = ('backup', 'core.py', 'exit-codes', 'README.md', 'LICENSE', 'example-config.yml')
FOLDERS = ('settings', 'collect', 'reports', 'storage', 'omp', 'power', 'spec')


def member(info):
    if '__pycache__' in Path(info.name).parts or info.name.endswith(('.pyc', '.pyo', '/.DS_Store')):
        return None
    if not (info.isfile() or info.isdir()):
        raise ValueError(f'not a plain file or directory: {info.name}')
    info.uid = info.gid = info.mtime = 0
    info.uname = info.gname = ''
    info.mode = 0o755 if info.isdir() or info.name == 'backup' else 0o644
    return info


def build(root, output):
    for entry in FILES + FOLDERS:
        path = root / entry
        if not (path.is_dir() if entry in FOLDERS else path.is_file()):
            raise ValueError(f'missing release entry: {entry}')
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('wb') as stream, gzip.GzipFile(filename='', fileobj=stream, mode='wb', mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode='w|', format=tarfile.GNU_FORMAT) as archive:
            for entry in FILES + FOLDERS:
                archive.add(root / entry, arcname=entry, filter=member)
    with output.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    line = f'{digest}  {output.name}\n'
    output.with_name(output.name + '.sha256').write_text(line, encoding='ascii')
    print(line, end='')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Build the backup release tarball.')
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--output', type=Path, default=Path('dist/backup.tar.gz'))
    args = parser.parse_args()
    try:
        build(args.root, args.output)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
