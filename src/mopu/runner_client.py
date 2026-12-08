"""Local-only protocol for the persistent, mutually exclusive Review Publisher."""
import asyncio
import contextlib
import json
import re
import socket
import stat

RECOVERY = '请检查并重启现有审稿台发布器（mobile-runner），再运行 mopu doctor；勿盲目重发已认领任务'


def socket_path(state):
    sock = state / 'review-runner.sock'
    try:
        mode = sock.lstat().st_mode
    except FileNotFoundError:
        raise RuntimeError('找不到审稿台执行器套接字；' + RECOVERY) from None
    if not stat.S_ISSOCK(mode):
        raise RuntimeError('审稿台执行器路径不是套接字；' + RECOVERY)
    return sock


def parse_response(raw):
    if not raw:
        raise RuntimeError('审稿台执行器未返回结果；' + RECOVERY)
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError('not an object')
        return value
    except ValueError:
        raise RuntimeError('审稿台执行器回执无法解析；' + RECOVERY) from None


def ping(state, timeout=1):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        try:
            conn.connect(str(socket_path(state)))
            conn.sendall(b'{"operation":"ping"}\n')
            with conn.makefile('rb') as reader:
                ok = parse_response(reader.readline(2048)).get('status') == 'pong'
        except (ConnectionError, TimeoutError):
            raise RuntimeError('审稿台执行器套接字不可达或未响应；' + RECOVERY) from None
    if not ok:
        raise RuntimeError('审稿台执行器不支持探活协议；' + RECOVERY)
    return True


def listening(state, timeout=.5):
    """Detect an older runner as well, even if it does not implement ping."""
    sock = state/'review-runner.sock'
    if not sock.exists():
        return False
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        try:
            conn.connect(str(socket_path(state)))
            return True
        except (ConnectionRefusedError, FileNotFoundError):
            return False


async def request(state, data):
    sock = socket_path(state)
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(sock), limit=1024*1024), 3)
    except (ConnectionRefusedError, FileNotFoundError, TimeoutError):
        raise RuntimeError('审稿台执行器套接字已残留或不可达；' + RECOVERY) from None
    try:
        writer.write(json.dumps(data).encode()+b'\n')
        await writer.drain()
        try:
            return parse_response(await asyncio.wait_for(reader.readline(), 1850))
        except (ConnectionError, TimeoutError):
            raise RuntimeError('审稿台执行器未返回结果；' + RECOVERY) from None
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()


async def run(state, draft, platform, preview):
    if not isinstance(draft, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', draft):
        raise ValueError('需要审稿台稿件 ID')
    return await request(state, {'draft':draft, 'platform':platform, 'preview':preview})


async def probe(state, platform):
    if platform is not None:
        return await request(state, {'operation':'probe', 'platform':platform})
    results = {}
    for name in ('xhs', 'douyin'):
        try:
            results[name] = await probe(state, name)
        except (RuntimeError, OSError, ValueError) as exc:
            results[name] = {'status':'failed', 'reason':str(exc)}
    return {'status':'preview' if all(v.get('status') == 'preview' for v in results.values()) else 'blocked',
            'results':results}
