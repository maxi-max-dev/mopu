"""One-screen diagnostics. No input, setting writes, or runtime restarts."""
import json
import os
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, ProxyHandler, build_opener

from .display_safety import check_ready, current_user_trusted
from .runner_client import ping
from .local_transport import adb_env
from .transport_guard import fault_document, pending_send
from .public_config import bridge_authority


def console_state(state):
    endpoint = json.loads((state/'endpoint.json').read_text())
    url = urlsplit(endpoint['url'])
    if url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port or url.path not in ('', '/'):
        raise ValueError('不是本机经纪人')
    req = Request(f'http://127.0.0.1:{url.port}/api/state', headers={'X-Phone-Token':endpoint['token']})
    with build_opener(ProxyHandler({})).open(req, timeout=2) as response:
        return json.load(response)


# Old APKs expose only all_paused. Neither the current heartbeat nor an
# empty registry can distinguish an old automatic hold from a human one.
_PAUSE_SOURCES = {
    'manual': '手机端手动全部暂停',
    'manual_and_stale': '手机端手动全部暂停，同时有心跳中断保护',
    'stale': '心跳中断自动暂停（仅当时的副屏）',
    'legacy': '旧版全部暂停，来源不明',
    'legacy_and_stale': '旧版全部暂停，来源不明，同时有心跳中断保护',
    'unknown': '全部暂停，来源不明',
}
_HANDBACK = '请打开手机上的「副屏实验台」，点「交还全部」'


def parse_phone_pause(raw):
    prefix, suffix = 'Result: Bundle[{result=', '}]'
    raw = raw.strip()
    if not raw.startswith(prefix) or not raw.endswith(suffix):
        raise ValueError('副屏实验台未返回状态')
    payload = json.loads(raw[len(prefix):-len(suffix)])
    if not isinstance(payload, dict) or type(payload.get('all_paused')) is not bool:
        raise ValueError('副屏实验台缺少有效的暂停状态')
    paused = payload['all_paused']
    source = payload.get('all_pause_source')
    if not paused:
        source = 'none'
    elif not isinstance(source, str) or source not in _PAUSE_SOURCES:
        source = 'unknown'
    stale = payload.get('stale')
    return {'all_paused': paused, 'source': source,
            'stale': stale if type(stale) is bool else None}


def describe_phone_pause(status):
    if status['all_paused'] is None:
        return '未知，未读到副屏实验台状态'
    source = status['source']
    if not status['all_paused']:
        return ('未全部暂停 · 当前无心跳' if status['stale'] else '未全部暂停')
    if source == 'stale':
        action = ('连接恢复后，可在悬浮岛点「继续全部」；旧副屏关闭后自动解除'
                  if status['stale'] else '在悬浮岛点「继续全部」，或关闭旧副屏自动解除')
    else:
        action = _HANDBACK
    return _PAUSE_SOURCES[source] + ' · ' + action


def report(state, *, runner=subprocess.run, broker=console_state, home=None):
    state = Path(state)
    home = Path(home) if home is not None else Path.home()
    place = Path(os.environ.get('REVIEW_PUBLISH_STATE', home/'Library/Application Support/ReviewPublisher'))
    rows = {}
    def load(path):
        try:
            out = json.loads(path.read_text())
            return out if isinstance(out, dict) else {}
        except (ValueError, OSError):
            return {}
    config = load(state/'config.json')
    queue = load(state/'queue.json')
    try:
        live = broker(state)
    except (ValueError, OSError, KeyError, TypeError):
        live = {}
    from . import __version__
    rows['版本'] = __version__ + (' / 服务 ' + str(live.get('server_version', '未知')) if live else '')
    rows['服务'] = ('已连接' if live.get('device', {}).get('connected') else '未连接') if live else '未运行/不可达'
    current = live.get('lease_task') or live.get('current')
    runner_ready = False
    try:
        runner_ready = ping(state)
        rows['审稿执行器'] = '已响应 ping'
    except (OSError, RuntimeError) as exc:
        rows['审稿执行器'] = str(exc)
    rows['租约'] = ('任务 ' + str(current)) if current else ('空闲' if live else '未知')
    displays = {d for item in live.get('multiscreen_jobs', []) if not item.get('finished_at')
                for d in (item.get('displays') or {}).values()}
    rows['副屏'] = ', '.join(map(str, sorted(displays))) or ('无' if live else '未知')
    fault = fault_document(state)
    marker = state/'transport-fault.json'
    rows['故障'] = ('维护暂停' if (state/'maintenance-paused.json').exists() else
                   str(fault.get('reason') or '未知传输故障') if marker.exists() else '无')
    rows['待核发送'] = '有，禁止自动恢复' if pending_send(queue.get('tasks', [])) else '无'
    rows['USB / ADB'] = '未配置'
    rows['亮屏 / 锁屏 / 插线常亮 / 可信设备'] = '未知'
    phone_pause = {'all_paused': None, 'source': 'unknown', 'stale': None}
    usb_ready = False
    if config.get('adb') and config.get('serial'):
        try:
            env = adb_env(config, state)
            mode = '私有' if config.get('host_transport') == 'unix' else '共享'
            def adb(*argv):
                return runner([config['adb'], *argv], env=env, capture_output=True,
                              text=True, check=True, timeout=3).stdout
            listing = adb('devices', '-l')
            listed = next((ln.split() for ln in listing.splitlines()
                           if ln.split()[:1] == [config['serial']]), [])
            status = listed[1] if len(listed) >= 2 else '未发现'
            usb_ready = status == 'device' and any(word.startswith('usb:') for word in listed[2:])
            rows['USB / ADB'] = f'{mode} ADB · ' + ('USB 已授权' if usb_ready else status)
            if usb_ready and not marker.exists() and not (state/'maintenance-paused.json').exists():
                def shell(*cmd): return adb('-s', config['serial'], 'shell', *cmd)
                try:
                    phone_pause = parse_phone_pause(shell('content', 'call', '--uri', bridge_authority(config),
                                                          '--method', 'status'))
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass
                awake, locked = check_ready(shell('dumpsys','power'), shell('dumpsys','window','policy'))
                stay = shell('settings','get','global','stay_on_while_plugged_in').strip()
                trustees = shell('dumpsys','trust')
                trust = '当前受信' if current_user_trusted(trustees) else '未证实可信设备免密'
                rows['亮屏 / 锁屏 / 插线常亮 / 可信设备'] = ' · '.join((
                    '亮屏' if awake else '息屏', '已解锁' if locked is False else '锁定' if locked else '锁屏未知',
                    'USB 常亮' if stay.isdigit() and int(stay)&2 else '未证实 USB 常亮', trust))
        except (OSError, ValueError, subprocess.SubprocessError):
            rows['USB / ADB'] += ' · 检查失败'
    rows['手机端全部暂停'] = describe_phone_pause(phone_pause)
    for platform, label in [('xhs','小红书'),('douyin','抖音'),('wechat','公众号'),('blog','博客')]:
        health = load(place/(platform+'.health.json'))
        p = place/(platform+'.health.json')
        try:
            fresh = time.time() - p.stat().st_mtime < 90
        except OSError:
            fresh = False
        rows[label] = ('就绪' if health.get('ready') else '等待') + (' · ' + str(health['reason'])[:70] if health.get('reason') else '') if fresh else '状态未知'
    from .publish_policy import web_account
    needs_runner = any(web_account(config,p) for p in ('xhs','douyin'))
    return {'ready': usb_ready and not marker.exists() and live.get('device', {}).get('connected', False)
            and (runner_ready or not needs_runner) and phone_pause['all_paused'] is not True,
            'phone_pause': phone_pause, 'rows': rows}
