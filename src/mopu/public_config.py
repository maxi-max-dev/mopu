"""Operator-specific values. Public code ships placeholders and refuses when unset."""
import os

PLACEHOLDER_ACCOUNT = 'YOUR_PUBLISH_ACCOUNT_LABEL'
DEFAULT_SCHEDULER = 'local/daily-scheduler'
DEFAULT_BRIDGE_AUTHORITY = 'content://dev.mopu.multiscreen.bridge'
DEFAULT_BRIDGE_PACKAGE = 'dev.mopu.multiscreen'
DEFAULT_CALCULATOR_PACKAGE = 'com.vendor.cn.calculator'

DEFAULT_RECRUITMENT = (
    {'package': 'com.example.recruit.a', 'platform': '招聘平台 A', 'launcher_label': '招聘平台 A'},
    {'package': 'com.example.recruit.b', 'platform': '招聘平台 B', 'launcher_label': '招聘平台 B'},
)

DEFAULT_BLOCKED_PREFIXES = (
    'moe.shizuku.',
    'com.android.dialer/',
    'com.android.contacts/',
    'com.vendor.cn.wallet/',
    'com.vendor.deviceshield/',
    'dev.mopu.multiscreen',
)


def publish_account_label(config):
    """On-screen account label. A missing or placeholder value must not publish."""
    if not isinstance(config, dict):
        return None
    value = config.get('publish_account_label')
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or value == PLACEHOLDER_ACCOUNT or len(value) > 80:
        return None
    return value


def daily_scheduler_path(config=None):
    raw = config.get('daily_scheduler_path') if isinstance(config, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        raw = os.environ.get('MOPU_DAILY_SCHEDULER')
    if not isinstance(raw, str) or not raw.strip():
        raw = DEFAULT_SCHEDULER
    return raw.strip()


def recruitment_platforms(config=None):
    raw = config.get('recruitment_platforms') if isinstance(config, dict) else None
    parsed = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            package, platform = item.get('package'), item.get('platform')
            if not isinstance(package, str) or not package or not isinstance(platform, str) or not platform:
                continue
            label = item.get('launcher_label')
            parsed.append({
                'package': package,
                'platform': platform,
                'launcher_label': label if isinstance(label, str) and label else platform,
            })
    return parsed or [dict(item) for item in DEFAULT_RECRUITMENT]


def blocked_component_prefixes(config=None):
    extra = []
    raw = config.get('blocked_component_prefixes') if isinstance(config, dict) else None
    if isinstance(raw, list):
        extra = [item for item in raw if isinstance(item, str) and item]
    return DEFAULT_BLOCKED_PREFIXES + tuple(extra)


def calculator_package(config=None):
    raw = config.get('vendor_calculator_package') if isinstance(config, dict) else None
    if isinstance(raw, str) and raw.startswith('com.') and '/' not in raw and '..' not in raw:
        return raw
    return DEFAULT_CALCULATOR_PACKAGE


def bridge_authority(config=None):
    raw = config.get('multiscreen_bridge_authority') if isinstance(config, dict) else None
    if isinstance(raw, str) and raw.startswith('content://') and ' ' not in raw and '..' not in raw:
        return raw
    return DEFAULT_BRIDGE_AUTHORITY


def bridge_package(config=None):
    raw = config.get('multiscreen_bridge_package') if isinstance(config, dict) else None
    if isinstance(raw, str) and raw.startswith('com.') and '/' not in raw and '..' not in raw:
        return raw
    return DEFAULT_BRIDGE_PACKAGE


def device_config(owner):
    device = getattr(owner, 'device', None)
    config = getattr(device, 'config', None)
    return config if isinstance(config, dict) else {}
