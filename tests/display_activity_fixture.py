"""Minimal Android 15 dumpsys fragments, based on the AOSP r1 dump methods."""

HOME = 'com.vendor.launcher3'
MAIL = 'com.google.android.gm'


def window_focus(package=HOME, *, fallback=False):
    current = 'null' if fallback else f'Window{{4b6 u0 {package}/.Main}}'
    return (f'Display: mDisplayId=0 (organized)\n  mCurrentFocus={current}\n'
            f'  mFocusedApp=ActivityRecord{{ef7 u0 {package}/.Main t1040}}\n'
            'Display: mDisplayId=60497\n'
            '  mCurrentFocus=Window{b14 u0 com.vendor.launcher3/.SecondaryDisplayLauncher}\n')


def task(package, ident=1040, record='ef7', *, visible=True, history=True):
    shown = str(visible).lower()
    return (f'  * Task{{46{ident:x} #{ident} type=standard A=10223:{package} U=0 visible={shown}'
            f' visibleRequested={shown} mode=fullscreen translucent=false sz={int(history)}}}\n'
            '    isSleeping=false\n'
            + (f'        Hist  #0: ActivityRecord{{{record} u0 {package}/.Main t{ident}}}\n'
               if history else ''))


def activities(primary=HOME, *, extra='', secondary='com.xingin.xhs'):
    secondary_record = f'ActivityRecord{{a27 u0 {secondary}/.Main t1050}}'
    return ('ACTIVITY MANAGER ACTIVITIES (dumpsys activity activities)\n'
            'Display #60497 (activities from top to bottom):\n'
            + task(secondary, 1050, 'a27') +
            '\nDisplay #0 (activities from top to bottom):\n'
            + task(primary) + extra +
            '\n  Resumed activities in task display areas (from top to bottom):\n'
            f'    Resumed: ActivityRecord{{ef7 u0 {primary}/.Main t1040}}\n'
            f'\n  ResumedActivity: {secondary_record}\n'
            '\nActivityTaskSupervisor state:\n')
