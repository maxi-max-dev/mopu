"""Read Android's effective display-zero geometry and foreground without input."""
import re
from typing import NamedTuple


class PrimaryActivities(NamedTuple):
    packages: frozenset[str]
    focused_package: str | None


_DISPLAY_ACTIVITIES = re.compile(r'Display #(\d+) \(activities from top to bottom\):')
_TASK = re.compile(r'\* Task\{[0-9a-f]+ #\d+ type=\w+ [^{}]*\bsz=\d+\}')
_ACTIVITY = re.compile(r'ActivityRecord\{[0-9a-f]+ u\d+ ([\w.]+)/[^\s}]+ t\d+[^}]*\}')
_ACTIVITY_LINE = re.compile(r'((?:\* )?Hist\s+#\d+: |Resumed: |topResumedActivity=)(.*)')
_ACTIVITY_LABEL = re.compile(r'(?:\*\s*)?Hist\b|Resumed(?=\s*:|\s+ActivityRecord\b|$)|topResumedActivity\b')


def _parse_primary_activities(raw):
    # Android 15 prints the per-display histories before the supervisor state.
    # The global ResumedActivity and waiting-to-stop/finish lists are NOT
    # scoped to the last display.
    lines = raw.splitlines()
    end = next((i for i, line in enumerate(lines) if line == 'ActivityTaskSupervisor state:'), None)
    error = '无法解析主屏活动栈'
    if end is None or not lines or lines[0] != 'ACTIVITY MANAGER ACTIVITIES (dumpsys activity activities)':
        raise RuntimeError(error)
    displays = []
    for i, line in enumerate(lines[:end]):
        if re.match(r'\s*Display\s+#', line):
            header = _DISPLAY_ACTIVITIES.fullmatch(line)
            if not header:
                raise RuntimeError(error)
            displays.append((i, int(header[1])))
    primary = [i for i, display in displays if display == 0]
    if len(primary) != 1:
        raise RuntimeError(error)
    start = primary[0]
    stop = next((i for i, _ in displays if i > start), end)
    packages, histories, focused = set(), set(), {}
    in_task = False
    # OEM details (including lines after Resumed) are not section boundaries.
    # Only stack records contribute package/focus evidence, and malformed records fail closed.
    for line in lines[start + 1:stop]:
        label = line.strip()
        if re.match(r'\*\s*Task\b', label):
            if not _TASK.fullmatch(label):
                raise RuntimeError(error)
            in_task = True
            # AOSP prints A=<uid>:<affinity>, I=<component> or aI=<component>.
            packages.update(re.findall(r'\sA=(?:\d+:)?([\w.]+)(?=\s|\})', label))
            packages.update(re.findall(r'\s(?:I|aI)=([\w.]+)/', label))
        elif _ACTIVITY_LABEL.match(label):
            entry = _ACTIVITY_LINE.fullmatch(label)
            record = _ACTIVITY.fullmatch(entry[2]) if entry else None
            if not record or not in_task:
                raise RuntimeError(error)
            packages.add(record[1])
            if 'Hist' in entry[1]:
                histories.add(record[0])
            if label.startswith('Resumed:'):
                focused[record[0]] = record[1]
    if not histories or not histories.issuperset(focused):
        raise RuntimeError(error)
    top = next(iter(focused.values())) if len(focused) == 1 else None
    return PrimaryActivities(frozenset(packages), top)


async def primary_activities(device):
    return _parse_primary_activities(await device.shell('dumpsys', 'activity', 'activities'))


def _effective(text, label, pattern):
    for kind in ('Override', 'Physical'):
        values = re.findall(r'(?m)^' + kind + ' ' + label + r':\s*(' + pattern + r')\s*$', text)
        if len(values) == 1:
            return values[0]
        if values:
            break
    raise RuntimeError(f'无法核对主屏 {label}')


async def geometry(shell, display=0):
    size = _effective(await shell('wm', 'size', '-d', str(display)), 'size', r'[1-9]\d{1,4}x[1-9]\d{1,4}')
    density = _effective(await shell('wm', 'density', '-d', str(display)), 'density', r'[1-9]\d{1,3}')
    return size, density


async def foreground(device, *, activities=None):
    # WindowManager tracks display zero independently of whichever display has keyboard focus.
    raw = await device.shell('dumpsys', 'window', 'displays')
    sections = re.split(r'(?m)^\s*Display: mDisplayId=(\d+)\b[^\n]*', raw)
    primary = next((part for ident, part in zip(sections[1::2], sections[2::2]) if ident == '0'), '')
    match = re.search(r'(?m)^\s*mCurrentFocus=Window\{[^\n]*?\bu\d+ ([\w.]+)/', primary)
    if match:
        return match[1]
    # When a new virtual display takes input focus, display zero reports
    # mCurrentFocus=null although its top activity is unchanged (seen on device-a,
    # Android 15). mFocusedApp stays with display zero's own top activity.
    match = re.search(r'(?m)^\s*mFocusedApp=ActivityRecord\{[^\n]*?\bu\d+ ([\w.]+)/', primary)
    if match:
        stack = activities if activities is not None else await primary_activities(device)
        if stack.focused_package == match[1]:
            return match[1]
        raise RuntimeError('无法核对主屏前台应用')
    from .primary_display import bridge
    package = (await bridge(device, 'primary_info')).get('package')
    if not package or not re.fullmatch(r'[A-Za-z0-9_.]+', package):
        raise RuntimeError('无法核对主屏前台应用')
    return package


def check_ready(power, window):
    wake = re.search(r'\bmWakefulness=(\w+)\b', power)
    awake = wake[1] == 'Awake' if wake else None
    locks = re.findall(r'\b(?:mShowingLockscreen|mKeyguardShowing|isStatusBarKeyguard)=(true|false)\b', window)
    if not locks:
        locks = re.findall(r'(?m)^\s*showing=(true|false)\s*$', window)
    return awake, any(x == 'true' for x in locks) if locks else None



def current_user_trusted(dump):
    # Trust in a secondary/work profile does not authorize waking display 0.
    users = re.split(r'(?m)^\s*User "[^"\n]+"[^\n]*\bflags=[^\n]*', dump)
    headers = re.findall(r'(?m)^\s*User "[^"\n]+"[^\n]*\bflags=[^\n]*', dump)
    active = [body for header, body in zip(headers, users[1:]) if '(current)' in header]
    return len(active) == 1 and bool(re.search(r'(?m)^\s*trusted=true\b', active[0]))


async def wake_for_publish(device, guard):
    """Return a stop code, or wake exactly once on independently proven trust."""
    async def state():
        return check_ready(await device.shell('dumpsys', 'power'),
                           await device.shell('dumpsys', 'window', 'policy'))
    awake, locked = await state()
    if locked is True:
        return 'phone_locked'
    if locked is not False or awake is None:
        return 'phone_state_unconfirmed'
    if awake:
        return None
    if not current_user_trusted(await device.shell('dumpsys', 'trust')):
        return 'phone_asleep_untrusted'
    awake, locked = await state()
    if locked is not False:
        return 'phone_locked' if locked else 'phone_state_unconfirmed'
    if awake:
        return None
    guard()
    await device.shell('input', 'keyevent', 'KEYCODE_WAKEUP')
    import asyncio
    for _ in range(5):
        await asyncio.sleep(.2)
        awake, locked = await state()
        if locked is True:
            return 'phone_locked'
        if awake and locked is False:
            return None
    return 'phone_wakeup_unconfirmed'
