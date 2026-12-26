import socket
import subprocess
import time

from core import Error


def _invoke(cmd, timeout, block):
    try:
        result = subprocess.run(cmd, timeout=timeout, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Error(124, f'{block}: command timed out', f'check {block}_cmd')
    except OSError:
        raise Error(1, f'{block}: cannot start command', f'check {block}_cmd')
    if result.returncode:
        raise Error(69 if result.returncode == 255 else 1,
                    f'{block}: command failed ({result.returncode})', f'check {block}_cmd')


def sleep(cfg):
    if cfg.get('sleep_cmd'):
        _invoke(cfg['sleep_cmd'], cfg['wake_limit'], 'sleep')
    return {'slept': bool(cfg.get('sleep_cmd'))}


def wake(cfg, on_wake=None):
    start = time.monotonic()
    limit = cfg['wake_limit']
    address = cfg.get('wake_address')
    sent = False
    while address:
        remaining = limit - (time.monotonic() - start)
        if remaining <= 0:
            raise Error(124, 'wake: target did not answer in time', 'check wake_address and wake_limit')
        host, port = address.rsplit(':', 1)
        try:
            with socket.create_connection((host.strip('[]'), int(port)), timeout=min(2, remaining)):
                break
        except OSError:
            if not cfg.get('wake_cmd'):
                raise Error(69, 'wake: target did not answer', 'check wake_address or supply wake_cmd')
        if not sent:
            _invoke(cfg['wake_cmd'], max(0, limit - (time.monotonic() - start)), 'wake')
            sent = True
            if on_wake:
                on_wake()
        else:
            time.sleep(min(1, remaining))
    if not address and cfg.get('wake_cmd'):
        _invoke(cfg['wake_cmd'], limit, 'wake')
        sent = True
        if on_wake:
            on_wake()
    return {'woke': sent, 'seconds': round(time.monotonic() - start, 3)}
