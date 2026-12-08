"""Typed material import for publish routes.

A publish grant records what was selected, but a grant alone must never be
enough to press submit. This module performs the actual import into the target
creative app's picker: the broker pushes each selected material to a
job-owned phone directory that MediaStore indexes, verifies size and SHA256
per material, and only then reports an import ledger. The submit path requires
that ledger to cover the grant's exact material set, in the grant's order.

The broker owns the transfer; the Mac worker never runs ADB and never reaches
into the primary screen's file picker or clipboard.
"""
import asyncio
import hashlib
import json
import re
import shlex
import time
from pathlib import Path
from urllib.parse import quote

from .tasks import atomic, now

CHUNK = 4 * 1024 * 1024
IMPORT_ROOT = '/sdcard/Pictures/MopuPublish'
MEDIA_SCAN = ['am', 'broadcast', '-a', 'android.intent.action.MEDIA_SCANNER_SCAN_FILE']
MEDIA_FILES = 'content://media/external_primary/file'


def import_folder(job_id, route):
    # MediaStore exposes only the leaf name. Keep the entire job ID so
    # different jobs cannot alias each other through a truncated prefix.
    if route == 'douyin':
        return f'mopu-{job_id}'
    if route == 'xhs':
        return f'mopu-{job_id}-xhs'
    return route


class MaterialImport:
    """Per-job material import ledger, one entry per selected material."""

    def __init__(self, backend):
        self.b = backend
        self.c = backend.c
        self.job = backend.job
        self.path = backend.folder / 'materials.json'
        self.data = self._load()

    def _load(self):
        if self.path.exists():
            return json.loads(self.path.read_text())
        return {'job_id': self.job['id'], 'imports': {}}

    def save(self):
        self.data['updated_at'] = now()
        atomic(self.path, self.data)

    def directory(self, route):
        ident = self.job['id']
        return f'{IMPORT_ROOT}/{ident}/{import_folder(ident, route)}'

    def record(self, route, material_id):
        return self.data['imports'].setdefault(route, {}).get(material_id)

    async def _guard(self):
        self.b.guard()

    async def _scan(self, route, remote):
        """Ask MediaStore to index one file; without this the picker may not
        show the material even though the bytes are on disk."""
        try:
            await self.b.adb('shell', *MEDIA_SCAN, '-d', f'file://{quote(remote)}')
        except Exception:
            # A scanner failure is not fatal by itself; the readback below is
            # what decides whether the material is actually usable.
            pass

    async def ensure_dir(self, route):
        directory = self.directory(route)
        q = shlex.quote(directory)
        await self.b.adb('shell', 'mkdir', '-p', directory)
        check = await self.b.adb('shell', f'test -d {q} && echo ok')
        if 'ok' not in check:
            raise RuntimeError('发布素材目录创建未读回；不继续导入')
        return directory

    async def import_material(self, route, material, index):
        """Push exactly one selected material and verify it byte for byte."""
        await self._guard()
        name = material['name']
        digest = material['sha256']
        local = self._local_path(material)
        remote = f'{self.directory(route)}/{name}'
        q = shlex.quote(remote)
        record = self.record(route, f"{digest}:{name}")
        if record and record.get('verified') and record.get('remote') == remote:
            return {**record, 'reused': True}
        size = local.stat().st_size
        if size != material.get('bytes', size):
            raise PermissionError('本批素材大小与授权记录不一致；拒绝导入')
        await self.ensure_dir(route)
        await self.b.adb('shell', f'test ! -L {q} && (test -f {q} || (set -C; : > {q}))')
        # Only the original whose signature the broker checked may enter this
        # private job directory. adb push carries the file bytes on its sync
        # channel; a shell dd command with no stdin would create an empty file.
        await self._guard()
        await self.b.adb('push', str(local), remote)
        await self._guard()
        observed = await self.b.adb('shell', f'stat -c %s {q} && sha256sum {q}')
        lines = observed.splitlines()
        actual_size = int(lines[0])
        actual_digest = lines[1].split()[0]
        if actual_size != size or actual_digest != digest:
            raise RuntimeError('素材导入读回不一致；本渠道停止，不提交')
        await self._scan(route,remote)
        record = {'material_id': f'{digest}:{name}', 'name': name, 'sha256': digest,
                  'bytes': size, 'remote': remote, 'order': index, 'verified': True,
                  'verified_at': now(), 'route': route}
        self.data['imports'].setdefault(route, {})[record['material_id']] = record
        self.save()
        return record

    def _local_path(self, material):
        job_id = (self.job.get('proof') or {}).get('job_id', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', job_id):
            raise PermissionError('缺少已确认稿件号')
        root = self.c.state_dir / 'review-media' / job_id
        name = material['name']
        if '/' in name or '\\' in name or name in ('', '.', '..'):
            raise ValueError('素材名必须是本批文件名')
        path = root / name
        if not path.is_file():
            raise PermissionError(f'本批素材在本机不存在：{name}')
        if path.resolve().parent != root.resolve():
            raise PermissionError('素材路径超出本机发布素材根目录')
        return path

    async def cleanup(self, route=None):
        """Remove this job's temporary phone media, only when it is safe.

        Safe means: no pending send on the route, and the route's display is no
        longer in use. Removal is verified by an absence readback; a failed
        readback keeps the record so a later pass can retry rather than
        claiming cleanup that did not happen.
        """
        routes = [route] if route else list(self.data.get('imports', {}))
        results = []
        for name in routes:
            rows = list(self.data.get('imports', {}).get(name, {}).values())
            if not rows:
                results.append({'route': name, 'removed': 0, 'reason': 'nothing_imported'})
                continue
            if self.job.get('_pending_send', {}).get('route') == name:
                results.append({'route': name, 'removed': 0, 'reason': 'pending_send_unconfirmed'})
                continue
            directory = self.directory(name)
            q = shlex.quote(directory)
            await self.b.adb('shell', f'rm -rf {q}')
            check = await self.b.adb('shell', f'test ! -e {q} && echo absent')
            absent = 'absent' in check
            results.append({'route': name, 'removed': len(rows) if absent else 0,
                            'verified_absent': absent, 'directory': directory,
                            'reason': None if absent else 'removal_not_read_back'})
            if absent:
                for row in rows:
                    row['cleaned_at'] = now()
        self.save()
        return {'job_id': self.job['id'], 'routes': results}

    async def ensure_set(self, route, grant):
        """Import the grant's exact material set, in the grant's order."""
        if route in ('douyin', 'xhs'):
            await self._purge_old_imports()
        ledger = []
        for index, material in enumerate(grant['selected_materials']):
            ledger.append(await self.import_material(route, material, index))
        return self.verify_set(route, grant, ledger)

    async def _purge_old_imports(self):
        """Retire verified imports from both routes before opening a picker."""
        root = self.b.folder.parent
        serial = self.c.device.serial
        jobs = self.c.multiscreen_jobs.jobs
        pending_tasks = {task['id'] for task in self.c.queue.data.get('tasks', [])
                         if task.get('pending_delivery')}
        for old in sorted(root.iterdir()):
            ident = old.name
            if (old == self.b.folder or not re.fullmatch(r'[0-9a-f]{20}', ident)
                    or old.is_symlink() or not old.is_dir()):
                continue
            live = jobs.get(ident)
            if live and (not live.get('finished_at') or live.get('_pending_send')
                         or live.get('task_id') in pending_tasks):
                continue
            manifest = root / f'{ident}.json'
            ledger = old / 'materials.json'
            if not ledger.is_file() or ledger.is_symlink() or manifest.is_symlink():
                continue
            try:
                saved = json.loads(manifest.read_text()) if manifest.is_file() else {}
                data = json.loads(ledger.read_text())
            except (OSError, ValueError):
                continue
            if (not isinstance(saved, dict) or not isinstance(data, dict)
                    or saved.get('task_id') in pending_tasks or data.get('job_id') != ident):
                continue
            changed = False
            for route, leaf in ((route, leaf) for route in ('douyin', 'xhs')
                                for leaf in (import_folder(ident, route), route)):
                parent = f'{IMPORT_ROOT}/{ident}'
                directory = f'{parent}/{leaf}'
                rows = []
                for row in data.get('imports', {}).get(route, {}).values():
                    name = row.get('name')
                    if (row.get('verified') is not True or row.get('route') != route
                            or serial in row.get('purged_on', ())
                            or not isinstance(name, str) or name in ('', '.', '..')
                            or re.search(r'[/\\\x00-\x1f]', name)
                            or row.get('remote') != f'{directory}/{name}'
                            or not re.fullmatch(r'[0-9a-f]{64}', str(row.get('sha256')))):
                        continue
                    if await self._remove_old_file(parent, directory, row):
                        rows.append(row)
                if rows:
                    await self._verify_unindexed(directory, rows)
                    # Do not delete directories with unknown files or links.
                    d, p = map(shlex.quote, (directory, parent))
                    safe = self._unlinked(parent, directory)
                    await self.b.adb('shell', f'if {safe}; then rmdir {d} {p} 2>/dev/null || true; fi')
                    for row in rows:
                        row.setdefault('purged_on', []).append(serial)
                    changed = True
            if changed:
                atomic(ledger, data)

    @staticmethod
    def _unlinked(*paths):
        return ' && '.join(f'test ! -L {shlex.quote(p)}' for p in
                           ('/sdcard/Pictures', IMPORT_ROOT, *paths))

    async def _remove_old_file(self, parent, directory, row):
        path = shlex.quote(row['remote'])
        regular = self._unlinked(parent, directory, row['remote'])
        # Check both provenance and the still-current bytes. A reused path
        # or linked directory is not permission to delete someone else's photo.
        result = await self.b.adb(
            'shell', f'if {regular}; then '
            f'if test -f {path}; then '
            f'actual=$(sha256sum < {path}) || exit 1; '
            f'if test "${{actual%% *}}" = {row["sha256"]}; then rm -- {path} || exit 1; fi; fi; '
            f'if test ! -e {path}; then echo absent; fi; fi')
        return result == 'absent'

    async def _verify_unindexed(self, directory, rows):
        relative = directory.removeprefix('/sdcard/') + '/'
        names = ','.join("'" + row['name'].replace("'", "''") + "'" for row in rows)
        where = shlex.quote(f"relative_path='{relative}' AND _display_name IN ({names})")

        async def absent():
            result = await self.b.adb('shell', 'content', 'query', '--uri', MEDIA_FILES,
                                      '--projection', '_id', '--where', where)
            if result == 'No result found.':
                return True
            if not re.fullmatch(r'Row: \d+ _id=\d+(?:\nRow: \d+ _id=\d+)*', result):
                raise RuntimeError('无法核对旧发布素材的媒体库记录；不继续导入')
            return False

        if await absent():
            return
        for row in rows:
            await self._scan(row['route'], row['remote'])
        for _ in range(5):
            await asyncio.sleep(.25)
            if await absent():
                return
        raise RuntimeError('旧发布素材仍在媒体库；不继续导入')

    def verify_set(self, route, grant, ledger):
        """The submit gate: imported count, order and hashes must match exactly."""
        expected = list(grant['material_ids'])
        actual = [f"{row['sha256']}:{row['name']}" for row in sorted(ledger, key=lambda r: r['order'])]
        if actual != expected:
            raise PermissionError('导入素材集合或顺序与发布授权不一致；禁止提交')
        if any(not row.get('verified') for row in ledger):
            raise PermissionError('存在未读回核验的素材；禁止提交')
        return {'route': route, 'imported': len(ledger), 'order': [row['name'] for row in ledger],
                'material_set_sha256': grant['material_set_sha256'], 'verified': True}

