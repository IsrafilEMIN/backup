import fcntl
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = json.loads((ROOT / 'spec/commands.json').read_text())
CASES = json.loads((ROOT / 'spec/recovery.json').read_text())
CODES = {row[0]: int(code) for code, row in json.loads((ROOT / 'exit-codes').read_text()).items()}


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.app = ROOT / 'backup'
        self.config = self.base / 'example-config.yml'
        shutil.copy(ROOT / self.config.name, self.config)
        self.cfg = json.loads(self.config.read_text())
        self.input = self.base / 'input'
        self.input.mkdir()
        (self.input / 'note').write_text('first copy\n')
        (self.base / 'published').mkdir(mode=0o755)
        self.summary = self.base / 'published/backup.json'
        self.env = {**os.environ, 'HOME': str(self.base), 'RESTIC_CACHE_DIR': str(self.base / 'cache')}

    def call(self, *args, case=None, config=True):
        command = [self.app, *args, '--json']
        if config:
            command.extend(['--config', self.config])
        p = subprocess.run(command, cwd=self.base, capture_output=True, env=self.env, timeout=45)
        self.assertEqual(p.returncode, CODES[CASES[case] if case else 'done'], (args, p.stdout, p.stderr))
        if args[0] == 'log':
            return [json.loads(line) for line in p.stdout.splitlines()]
        data = json.loads(p.stdout)
        self.assertEqual(data['format'], SPEC['format'])
        if args[0] == 'status' and 'state' in data:
            self.assertLessEqual(set(SPEC['status']), data.keys())
            self.assertEqual(data['state'], 'attention' if case else 'ok')
            for msg in data['messages']:
                self.assertLessEqual(set(SPEC['message']), msg.keys())
        elif case:
            self.assertLessEqual(set(SPEC['error']), data.keys())
            self.assertEqual(data['code'], p.returncode)
        return data

    def initialize(self):
        self.call('setup')
        self.call('init')

    def test_contract_and_local_status(self):
        self.call('status', case='missing config', config=False)
        self.call('unknown', case='wrong command', config=False)
        self.call('status', case='no copy')
        self.assertFalse((self.base / 'state').exists())
        self.call('run', case='missing secret')
        self.call('status', '--published', self.summary, config=False, case='published failure')
        with (self.base / 'state/lock').open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.call('run', case='busy lock')

    def test_readme_and_clean_account_restore(self):
        package = self.base / 'backup.tar.gz'
        subprocess.run([sys.executable, ROOT / 'tools/release.py', '--output', package], check=True)
        with tarfile.open(package) as archive:
            core = [entry for entry in archive if entry.name.split('/')[0] != 'omp']
            archive.extractall(self.base / 'app', members=core, filter='data')
        self.app = self.base / 'app/backup'
        self.initialize()
        run = self.call('run')['run']
        self.call('status')
        self.call('status', '--published', self.summary, config=False)
        records = self.call('log', '--run', run)
        self.assertEqual([row['block'] for row in records], CASES['successful run'])
        for row in records:
            self.assertLessEqual(set(SPEC['log']), row.keys())
        self.assertEqual(self.call('log', '--last', '1'), records[-1:])
        self.cfg['data_dir'] = 'other-account'
        self.config.write_text(json.dumps(self.cfg))
        self.call('restore', 'notes', 'latest', 'note', 'recovered')
        self.assertEqual((self.base / 'recovered/note').read_text(), 'first copy\n')
        self.call('restore', 'notes', 'latest', '.', 'recovered', case='nonempty target')
        stale = json.loads(self.summary.read_text())
        stale['generated_at'] = '2000-01-01T00:00:00Z'
        self.summary.write_text(json.dumps(stale))
        self.call('status', '--published', self.summary, case='stale publication', config=False)

    def test_failed_reader_cannot_replace_good_copy(self):
        self.initialize()
        self.call('run')
        (self.input / 'note').write_text('must not become good')
        self.cfg['sources'] = [
            {'name': 'notes', 'source_cmd': [sys.executable, '-c',
                'import tarfile,sys; t=tarfile.open(fileobj=sys.stdout.buffer,mode="w|"); '
                't.add("input/note",arcname="note"); t.close(); sys.exit(9)']},
            {'name': 'second', 'path': 'input'}]
        self.config.write_text(json.dumps(self.cfg))
        self.call('run', case='failed reader')
        self.call('check', 'all')
        self.call('forget', 'notes', case='blocked retention')
        for source in ('notes', 'second'):
            self.call('restore', source, 'latest', '.', source)
        self.assertEqual((self.base / 'notes/note').read_text(), 'first copy\n')
        self.assertEqual((self.base / 'second/note').read_text(), 'must not become good')

    def test_trial_isolated_from_nightly(self):
        self.initialize()
        self.call('run', '--trial', case='normal trial name')
        self.cfg['sources'][0]['name'] = 'trial-notes'
        self.cfg.update(wake_cmd=[sys.executable, '-c', 'open("awake","w").close()'],
                        sleep_cmd=[sys.executable, '-c', 'import os;os.unlink("awake")'])
        self.config.write_text(json.dumps(self.cfg))
        run = self.call('run', '--trial')['run']
        self.assertFalse(self.summary.exists())
        self.assertFalse((self.base / 'awake').exists())
        self.assertEqual([row['block'] for row in self.call('log', '--run', run)], CASES['trial run'])
        self.call('restore', 'trial-notes', 'latest', 'note', 'result')
        self.assertEqual((self.base / 'result/note').read_bytes(), (self.input / 'note').read_bytes())

    def test_sqlite_in_wal_is_restorable(self):
        self.initialize()
        db = sqlite3.connect(self.input / 'memory.db')
        self.addCleanup(db.close)
        db.execute('pragma journal_mode=wal')
        db.execute('create table notes(text)')
        db.execute("insert into notes values('durable')")
        db.commit()
        snapshot = self.call('save', 'notes')['snapshot']
        self.call('forget', 'notes', case='blocked retention')
        self.call('check', snapshot)
        self.call('restore', 'notes', 'latest', '.', 'restored')
        folder = self.base / 'restored'
        self.assertEqual({p.name for p in folder.iterdir()}, {'note', 'memory.db'})
        copy = sqlite3.connect(folder / 'memory.db')
        self.addCleanup(copy.close)
        self.assertEqual(copy.execute('select * from notes').fetchall(), [('durable',)])

    def test_wake_failure_and_recovery(self):
        self.initialize()
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.bind(('localhost', 0))
        self.cfg.update(wake_address=f'localhost:{sock.getsockname()[1]}', wake_limit=1,
                        alert=[sys.executable, '-c', 'import sys;open("events","a").write(sys.stdin.read().strip()+"\\n")'])
        self.config.write_text(json.dumps(self.cfg))
        self.call('wake', case='wake failed')
        self.assertEqual(json.loads((self.base / 'events').read_text())['event'], CASES['wake alerts'][0])
        self.call('run', case='wake failed')
        report = self.call('status', '--published', self.summary, config=False, case='published failure')
        self.assertEqual([m['id'] for m in report['messages']], ['wake'])
        self.cfg['wake_cmd'] = [sys.executable, '-c', 'import time;time.sleep(5)']
        self.config.write_text(json.dumps(self.cfg))
        self.call('wake', case='wake deadline')
        sock.listen()
        self.call('run')
        events = [json.loads(line) for line in (self.base / 'events').read_text().splitlines()]
        self.assertEqual([e['event'] for e in events], CASES['wake alerts'])
