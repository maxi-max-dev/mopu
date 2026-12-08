"""Optional private AF_UNIX transport. Never fall back to TCP on failure."""
import asyncio
import os
import secrets
import stat
from pathlib import Path


def private_directory(config, state):
    mode = config.get('host_transport', 'tcp')
    if mode == 'tcp':
        return None
    if mode != 'unix':
        raise ValueError('Unknown host_transport; refusing automatic TCP fallback')
    state = Path(state)
    parent = state.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise PermissionError('Transport state directory must be owned by this user and not writable by others')
    directory = state / 'sockets'
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise PermissionError('Private socket directory must be an owned real directory with mode 0700')
    if len(os.fsencode(directory / 'f-0123456789ab.sock')) >= 104:
        raise ValueError('Private socket path exceeds macOS AF_UNIX limit; choose a shorter state path')
    return directory


def adb_env(config, state):
    env = dict(os.environ)
    directory = private_directory(config, state)
    if directory is not None:
        path = directory / 'adb.sock'
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise PermissionError('ADB socket path is not an owned socket; preserving it')
        env['ADB_SERVER_SOCKET'] = 'localfilesystem:' + str(path)
        for key in ('ANDROID_ADB_SERVER_ADDRESS', 'ANDROID_ADB_SERVER_PORT'):
            env.pop(key, None)
    return env


def backend_env(config, state):
    env = adb_env(config, state)
    env['MOBILEMCP_DISABLE_TELEMETRY'] = '1'
    env['PATH'] = str(Path(config['adb']).parent) + os.pathsep + os.environ.get('PATH', '')
    if config.get('host_transport') == 'unix':
        # MobileCLI's native Android agent creates an additional TCP forward.
        # The upstream legacy Android implementation uses the inherited ADB
        # transport directly and supports the console's screen/input tools.
        env['MOBILEMCP_LEGACY_ROBOT'] = '1'
    return env


async def create_forward(config, state, adb, remote):
    directory = private_directory(config, state)
    if directory is None:
        return int(await adb('forward', 'tcp:0', remote))
    endpoint = 'localfilesystem:' + str(directory / ('f-' + secrets.token_hex(6) + '.sock'))
    await adb('forward', '--no-rebind', endpoint, remote)
    return endpoint


def forward_spec(endpoint):
    if isinstance(endpoint, int) and 0 < endpoint < 65536:
        return f'tcp:{endpoint}'
    if isinstance(endpoint, str) and endpoint.startswith('localfilesystem:/'):
        return endpoint
    raise ValueError('Invalid owned transport endpoint')


async def open_forward(endpoint):
    spec = forward_spec(endpoint)
    if spec.startswith('localfilesystem:'):
        return await asyncio.open_unix_connection(spec.removeprefix('localfilesystem:'))
    return await asyncio.open_connection('127.0.0.1', endpoint)
