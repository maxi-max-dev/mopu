"""Offline-testable service connection and one-shot fault recovery."""
import asyncio
import json
import os
import re
import time

from .tasks import atomic
from .transport_guard import fault_document, pending_send, recent_recoveries, recovery_allowed


def active_work(c):
    return any(not worker.done() for worker in c.multiscreen_jobs.workers)


async def background_connect(device):
    # Even after an explicit prior foreground session, the watchdog never
    # opens a main-display stream or invokes quiet/wake/screen-off.
    device.prefer_background = True
    await device.connect()


async def connect_once(console):
    c = console
    async with c.transition, c.op:
        if not c.wanted:
            return False
        if c.device.connected:
            return True
        if active_work(c) or pending_send(c.queue.data['tasks']):
            return False
        await c.device.close()
        await background_connect(c.device)
        c.usb_failures = 0
        if not active_work(c) and not await c.resume_after_reconnect():
            # Connecting transport is not handing over input or issuing a lease.
            c.queue.event('设备已自动连接；现有操作权限不变')
        return True


async def recover_once(console):
    c = console
    async with c.transition, c.op:
        if not c.wanted or active_work(c) or pending_send(c.queue.data['tasks']):
            return False
        state = c.state_dir
        fault = fault_document(state)
        record = state / 'transport-recovery.json'
        attempted = time.time()
        history = recent_recoveries(state, attempted)
        if fault.get('at') and len(history) >= 3:
            previous = json.loads(record.read_text())
            if previous.get('halted_fault_at') != fault['at']:
                atomic(record, {**previous, 'halted_fault_at':fault['at']})
                c.queue.event('一小时内已自动恢复三次；等待显式恢复，不重放任务')
            return False
        if not recovery_allowed(state, c.queue.data['tasks']):
            return False
        receipt = {'fault_at': fault['at'], 'attempted_at':attempted, 'status':'attempting',
                   'attempts': [*history, attempted]}
        atomic(record, receipt)
        # Do not queue any new input while the persistent latch is being moved.
        # Invalidate the live owner before any await, preserving the send ledger.
        c.queue.revoke_continuations('连接故障：不重放输入，旧审批已停')
        c.queue.invalidate('连接故障：不重放输入')
        c.queue.owner = 'paused'
        c.queue.intake_open = False
        c.queue.intake_task = None
        c.grace = None
        c.queue.save()
        marker = state / 'transport-fault.json'
        try:
            await c.device.close()
            if fault_document(state) != fault:
                raise RuntimeError('出现新的传输故障')
            os.replace(marker, state / f"transport-fault.archived-{time.time_ns()}.json")
            c.device.transport_fault = None
            await asyncio.wait_for(background_connect(c.device), 55)
            receipt['status'] = 'connected'
            c.retries, c.retry_at = 0, None
            c.usb_failures = 0
            c.queue.event('传输已恢复一次；旧任务不重放')
            return True
        except BaseException:
            if not marker.exists():
                atomic(marker, fault)
            c.device.transport_fault = fault['reason']
            receipt['status'] = 'held'
            raise
        finally:
            atomic(record, receipt)


async def tick(console):
    c = console
    if not c.wanted or c.op.locked() or c.transition.locked():
        return
    if (c.state_dir / 'maintenance-paused.json').exists():
        return
    if (c.state_dir / 'transport-fault.json').exists():
        try:
            await recover_once(c)
        except (RuntimeError, TimeoutError, OSError, ValueError):
            c.queue.event('自动恢复未成功，保留故障标记及发送记录')
        return
    if c.device.connected:
        # Background mode has no video stream whose EOF would report USB loss.
        now = time.monotonic()
        if not c.device.background_mode or now < getattr(c,'next_usb_check',0):
            return
        c.next_usb_check = now+12
        async with c.transition, c.op:
            if active_work(c) or pending_send(c.queue.data['tasks']):
                c.usb_failures = 0
                return
            try:
                rows = await c.device.adb('devices', '-l', timeout=4, fault_on_timeout=False)
                online = any(row.split()[:2] == [c.device.serial,'device'] and re.search(r'\busb:', row)
                             for row in rows.splitlines())
            except (RuntimeError, OSError, TimeoutError):
                online = False
            if online or active_work(c) or pending_send(c.queue.data['tasks']):
                c.usb_failures = 0
                return
            c.usb_failures = getattr(c, 'usb_failures', 0) + 1
            if c.usb_failures >= 2:
                c.disconnected(allow_resume=False)
                await c.device.close()
        return
    if c.retry_at is None or time.monotonic() < c.retry_at:
        return
    try:
        if await connect_once(c):
            c.retries, c.retry_at = 0, None
    except (RuntimeError, OSError, ValueError, TimeoutError) as exc:
        c.retries += 1
        c.retry_at = time.monotonic() + min(60, 2 ** min(c.retries, 6))
        c.device.error = str(exc)
