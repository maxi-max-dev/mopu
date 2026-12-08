"""Fail closed after a stuck host transport; never restart or replay a command."""
import asyncio
import contextlib
import os
import signal
import time
from pathlib import Path


def require_enabled(state):
    if (Path(state) / 'maintenance-paused.json').exists():
        raise RuntimeError('Mopu 已暂停维护；任务记录保留，需明确恢复后再启动')


def group_exists(pid):
    try:
        os.killpg(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


async def stop_process(process, *, group=False, grace=1.0):
    """Bound both TERM and KILL waits. A kernel-blocked process may never exit."""
    if not group and getattr(process, 'returncode', None) is not None:
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError):
            if group:
                os.killpg(process.pid, sig)
            elif sig == signal.SIGTERM:
                process.terminate()
            else:
                process.kill()
        try:
            await asyncio.wait_for(process.wait(), grace)
            if not group:
                return True
            # The parent can exit while an ADB descendant is still stuck.
            deadline = time.monotonic() + grace
            while group_exists(process.pid):
                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(.02)
            else:
                return True
        except asyncio.TimeoutError:
            pass
    return False

RECOVERABLE = {
    'adb_timeout', 'adb_cleanup_stuck', 'control_write_timeout', 'backend_timeout',
    'backend_cleanup_stuck', 'stream_cleanup_stuck', 'multiscreen_cleanup_stuck',
    'decoder_cleanup_stuck', 'multiscreen_model_cleanup_stuck',
}


def pending_send(tasks):
    # A row the user explicitly deferred or skipped is reconciled history, as in
    # continuation's ledger summary; only open uncertain/pending rows block.
    return any(t.get('pending_delivery') or any(
        row.get('outcome') in ('pending', 'uncertain')
        and not (row.get('skip_receipt') or row.get('deferred_at'))
        for row in t.get('deliveries', [])) for t in tasks)


def fault_document(state):
    import json
    try:
        value = json.loads((Path(state) / 'transport-fault.json').read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def recent_recoveries(state, now):
    import json
    try:
        previous = json.loads((Path(state) / 'transport-recovery.json').read_text())
    except FileNotFoundError:
        return []
    if not isinstance(previous, dict) or type(previous.get('attempted_at')) not in (int, float):
        raise ValueError('自动恢复记录无效')
    rows = previous.get('attempts', [previous['attempted_at']])
    if not isinstance(rows, list) or any(type(x) not in (int, float) for x in rows):
        raise ValueError('自动恢复记录无效')
    return [x for x in rows if now - x < 3600]


def recovery_allowed(state, tasks, *, check_pid=os.kill):
    import json
    state = Path(state)
    fault = fault_document(state)
    if ((state / 'maintenance-paused.json').exists() or pending_send(tasks)
            or fault.get('reason') not in RECOVERABLE or type(fault.get('at')) not in (int, float, str) or not fault.get('at')):
        return False
    try:
        previous = json.loads((state / 'transport-recovery.json').read_text())
        now = time.time()
        if (previous.get('halted_fault_at') == fault['at'] or previous['fault_at'] == fault['at']
                or now - previous['attempted_at'] < 60
                or len(recent_recoveries(state, now)) >= 3):
            return False
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
    pid = fault.get('pid')
    if type(pid) is int and pid > 0:
        try:
            check_pid(pid, 0)
            return False
        except ProcessLookupError:
            pass
        except PermissionError:
            return False
    return True
