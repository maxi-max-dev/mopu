"""Prepare an isolated release and atomically select it while the broker is idle."""
import contextlib
import fcntl
import json
import os
import plistlib
import re
import secrets
import sqlite3
import subprocess
import sys
from pathlib import Path

from .transport_guard import pending_send

RELEASE = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+(?:[A-Za-z0-9.+-]*)')


def version_dir(state, version):
    if not isinstance(version, str) or not RELEASE.fullmatch(version):
        raise ValueError('需要明确的发行版本号')
    return Path(state) / 'releases' / version


@contextlib.contextmanager
def idle(state):
    # Hold both locks through the symlink exchange. A running interpreter may
    # lazy-import files later, so a live broker cannot be switched underneath.
    try:
        config = json.loads((state / 'config.json').read_text())
    except FileNotFoundError:
        config = {}
    paths = [state / 'server.lock', Path(config.get('operation_lock') or state / 'operation.lock')]
    with contextlib.ExitStack() as stack:
        for name in dict.fromkeys(paths):
            lock = stack.enter_context(name.open('a+'))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Mopu 或手机操作仍在运行；尚未切换版本') from None
        db = sqlite3.connect(state/'mobile-runner.runtime.sqlite', timeout=0)
        stack.callback(db.close)
        try:
            db.execute('BEGIN EXCLUSIVE')
        except sqlite3.OperationalError as exc:
            raise RuntimeError('mobile-runner 正在运行或其锁不可用；尚未切换版本') from exc
        from .runner_client import listening
        if listening(state):
            raise RuntimeError('mobile-runner 正在运行；尚未切换版本')
        marker = state / 'queue.json'
        queue = json.loads(marker.read_text()) if marker.exists() else {}
        tasks = queue.get('tasks', [])
        if pending_send(tasks):
            raise RuntimeError('还有待核发送；尚未切换版本')
        if any(row.get('state') in ('approved', 'active') and row.get('expires_at', 0) > __import__('time').time()
               for task in tasks for row in task.get('reviews', [])):
            raise RuntimeError('还有有效审批阶段；尚未切换版本')
        yield


def prepare(state, version, wheel, wheelhouse):
    """Install only local wheels. A failed release directory remains for diagnosis."""
    dest = version_dir(state, version)
    if not wheel.is_file() or not wheelhouse.is_dir():
        raise ValueError('需要本地 Mopu wheel 和依赖 wheelhouse')
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest.mkdir(mode=0o700)
    subprocess.run([sys.executable, '-m', 'venv', str(dest)], check=True)
    executable = dest / 'bin/python'
    subprocess.run([str(executable), '-m', 'pip', 'install', '--no-index', '--find-links', str(wheelhouse),
                    str(wheel)], check=True)
    release_check(dest, version)
    return {'prepared': str(dest), 'version': version}


def release_check(dest, version):
    if not dest.is_dir() or dest.is_symlink():
        raise ValueError('安装版本目录不存在或不是实体目录')
    python = dest / 'bin/python'
    check = 'from mopu import __version__; import importlib.metadata as m; assert m.version("mopu")==__version__; print(__version__)'
    result = subprocess.run([str(python), '-I', '-c', check], capture_output=True, text=True, timeout=12)
    if result.returncode or result.stdout.strip() != version:
        raise RuntimeError('目录中的可执行包版本不匹配')
    if not (dest / 'bin/mopu').is_file():
        raise RuntimeError('安装版本缺少 CLI')


def _target(state, name):
    link = state / name
    if link.is_symlink():
        target = os.readlink(link)
        prefix, sep, version = target.partition('/')
        if prefix == 'releases' and sep and RELEASE.fullmatch(version):
            return version
        if target == 'venv' and (state / 'venv/bin/python').is_file():
            return 'legacy'
        raise RuntimeError('运行链接不是本机版本目录；未修改')
    if link.exists():
        raise RuntimeError('运行路径不是链接；未覆盖原文件')
    return None


def _link(state, name, version):
    tmp = state / ('.' + name + '-' + secrets.token_hex(6))
    tmp.symlink_to('venv' if version == 'legacy' else 'releases/' + version)
    os.replace(tmp, state / name)


def switch(state, version=None, *, rollback=False):
    state = Path(state)
    with idle(state):
        current = _target(state, 'current')
        previous = _target(state, 'previous')
        if rollback:
            version = previous
        if version is None:
            raise ValueError('没有可回滚的上一版')
        if version != 'legacy':
            release_check(version_dir(state, version), version)
        elif not rollback:
            raise ValueError('旧版只作为回滚目标')
        if version != current:
            prior = current or ('legacy' if (state / 'venv/bin/python').is_file() else None)
            if prior:
                _link(state, 'previous', prior)
            _link(state, 'current', version)
        return {'active':version, 'previous':current}


def launch_agent(state):
    state = Path(state).absolute()
    return plistlib.dumps({
        'Label': 'app.mopu.serve',
        'ProgramArguments': [str(state/'current/bin/python'), '-m', 'mopu.cli', '--state', str(state), 'serve'],
        'RunAtLoad': True, 'KeepAlive': {'SuccessfulExit': False}, 'ThrottleInterval': 15,
        'ProcessType': 'Background', 'EnvironmentVariables': {'MOPU_BACKGROUND_ONLY':'1', 'PYTHONUNBUFFERED':'1'},
        'StandardOutPath': str(state/'console.log'), 'StandardErrorPath': str(state/'console.log'),
        'Umask': 0o077,
    })



def probe_launch_agent(state):
    state = Path(state).absolute()
    return plistlib.dumps({
        'Label':'app.mopu.probe',
        'ProgramArguments':[str(state/'current/bin/python'), '-m', 'mopu.cli', '--state', str(state), 'run', 'probe'],
        'StartCalendarInterval':{'Hour':9, 'Minute':0},
        'ProcessType':'Background', 'Umask':0o077,
        'StandardOutPath':str(state/'probe.log'), 'StandardErrorPath':str(state/'probe.log'),
    })
