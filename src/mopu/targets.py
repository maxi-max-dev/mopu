"""Exact targets resolved from a fresh accessibility read; no screen cache."""
import json
import re

FIELDS = {'id', 'text', 'label', 'type'}
QUOTED = r'"(?:\\.|[^"\\])*"'
ATTRIBUTE = r'(?:text|label|name|value|id)=' + QUOTED
ROW = re.compile(
    r'(?:@\S+ )?(\S+)((?: ' + ATTRIBUTE + r')*) at=(-?\d+),(-?\d+) size=(\d+)x(\d+)'
    r'((?: (?:focused|selected|checked|disabled|\[(?:focused|selected|checked|disabled)\]))*)')


def validate_target(target):
    if not isinstance(target, dict) or not target or set(target) - FIELDS or not any(k in target for k in ('id', 'text', 'label')):
        raise ValueError('target需指定id/text/label，可附type；不支持索引或模糊匹配')
    if any(not isinstance(v, str) or not v.strip() or len(v) > 500 for v in target.values()):
        raise ValueError('target字段需为1至500字')


def elements(content):
    for block in content:
        if block.get('type') != 'text':
            continue
        for line in block.get('text', '').splitlines():
            row = ROW.fullmatch(line)
            if row is None:
                continue
            fields = {'type': row[1]}
            for match in re.finditer(r'(text|label|name|value|id)=(' + QUOTED + r')', row[2]):
                try:
                    fields[match[1]] = json.loads(match[2])
                except ValueError:
                    continue
            yield fields, tuple(map(int, row.group(3, 4, 5, 6))), 'disabled' not in row[7]


def resolve_target(content, target):
    validate_target(target)
    found = [(rect, enabled) for fields, rect, enabled in elements(content)
             if all(fields.get(k) == v for k, v in target.items())]
    if len(found) != 1:
        return None, 'target_missing' if not found else 'target_ambiguous'
    (x, y, w, h), enabled = found[0]
    if not enabled or min(x, y) < 0 or min(w, h) <= 0:
        return None, 'target_unavailable'
    return {'x': x + w // 2, 'y': y + h // 2}, 'target_matched'
