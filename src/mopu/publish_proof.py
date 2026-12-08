"""Review-publisher proof: the only way to mint a publish authorization.

The Mac publisher signs the *review request itself* with a key that lives in
the Mopu state directory. The broker verifies that proof before it will create
a publish display task or dispatch anything. This is what makes the grant
traceable to a real operator-confirmed review item rather than to "some registered
agent made a Mopu task".

Wire format (both sides must agree exactly):

* ``payload`` is the UTF-8 JSON text of the review request, then base64url
  encoded (no padding) into an ASCII string.
* ``signature`` is ``HMAC-SHA256(key, payload_ascii_string)`` as lowercase hex.
* ``key`` is 32 raw bytes in ``<state>/review-publisher.key``, mode 0600.

The signed JSON must contain every field the broker will act on, so a
signature cannot be replayed against different text, a different image order,
a different account or a later deadline.
"""
import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import time
from pathlib import Path

KEY_NAME = 'review-publisher.key'
PROOF_FIELDS = {'job_id', 'version_id', 'platform', 'account', 'title', 'body',
                'images', 'expires_at'}
HASH_RE = re.compile(r'^[0-9a-f]{64}$')
PLATFORMS = {'xhs', 'douyin'}


def key_path(state):
    return Path(state) / KEY_NAME


def load_key(state, create=False):
    """Read the 32-byte review-publisher key. Never logs or returns it."""
    path = key_path(state)
    if not path.exists():
        if not create:
            raise PermissionError(f'缺少发布者密钥 {path}；请先在 Mopu 状态目录安装它')
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, secrets.token_bytes(32))
        finally:
            os.close(fd)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError('发布者密钥必须是本用户拥有的普通文件')
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise PermissionError('发布者密钥权限必须为0600')
    key = path.read_bytes()
    if len(key) != 32:
        raise PermissionError('发布者密钥必须为32字节')
    return key


def decode_payload(payload):
    """base64url payload -> the exact signed UTF-8 JSON text."""
    if not isinstance(payload, str) or not payload:
        raise ValueError('proof.payload 必须为base64url字符串')
    if not re.fullmatch(r'[A-Za-z0-9_-]+', payload):
        raise ValueError('proof.payload 必须是base64url（无填充）')
    padded = payload + '=' * (-len(payload) % 4)
    try:
        text = base64.urlsafe_b64decode(padded).decode('utf-8')
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError('proof.payload 不是有效的UTF-8 base64url JSON') from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise ValueError('proof.payload 解码后不是JSON') from exc
    if not isinstance(document, dict):
        raise ValueError('proof.payload 必须是JSON对象')
    return text, document


def verify_proof(state, proof, seen=None, config=None):
    """Verify signature, schema, deadline and freshness; return the document.

    A proof is one-use: the caller passes the already-consumed ``seen`` mapping
    so a replay of the same signature is rejected even inside its deadline.
    """
    if not isinstance(proof, dict) or set(proof) != {'payload', 'signature'}:
        raise ValueError('proof 只允许 payload 与 signature')
    signature = proof.get('signature')
    if not isinstance(signature, str) or not HASH_RE.match(signature):
        raise ValueError('proof.signature 必须为小写十六进制HMAC-SHA256')
    text, document = decode_payload(proof.get('payload'))
    key = load_key(state)
    # The signature covers the payload ASCII string exactly as transmitted,
    # so it is stable across JSON encoders and cannot be re-derived for
    # different text.
    expected = hmac.new(key, proof['payload'].encode('ascii'), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise PermissionError('发布证明签名不匹配；拒绝创建发布副屏或发送')
    missing = PROOF_FIELDS - set(document)
    if missing:
        raise ValueError('发布证明缺少字段：' + ', '.join(sorted(missing)))
    if 'intent' in document and document['intent'] != 'preview':
        raise ValueError('发布 intent 只支持 preview')
    if 'review_document_id' in document or 'review_account_id' in document:
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', str(document.get('review_account_id') or '')):
            raise ValueError('网页授权必须绑定平台账号 ID')
        if (not isinstance(document.get('review_document_id'), str) or
                not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', document['review_document_id'])):
            raise ValueError('网页授权必须绑定稿件')
    extra = set(document) - PROOF_FIELDS - {'intent', 'review_document_id','review_account_id','review_issued_at'}
    if extra:
        raise ValueError('发布证明含未知字段：' + ', '.join(sorted(extra)))
    for field in ('job_id', 'version_id', 'title', 'body', 'account'):
        if not isinstance(document[field], str) or not document[field].strip():
            raise ValueError(f'发布证明 {field} 必须为非空文字')
    if document['platform'] not in PLATFORMS:
        raise ValueError('发布证明 platform 必须为 xhs 或 douyin')
    from .public_config import publish_account_label
    label = publish_account_label(config)
    if not label or document['account'] != label:
        raise PermissionError('未配置 publish_account_label，或发布证明账号与配置不一致；拒绝发布')
    images = document['images']
    if not isinstance(images, list) or not 1 <= len(images) <= 18:
        raise ValueError('发布证明 images 必须为1至18项')
    names = set()
    for item in images:
        if not isinstance(item, dict) or set(item) != {'name', 'sha256'}:
            raise ValueError('images 每项只允许 name 与 sha256')
        name, digest = item['name'], item['sha256']
        if not isinstance(name, str) or not name.strip() or len(name) > 160 or '/' in name or '\\' in name:
            raise ValueError('images.name 必须是本批文件名，不能是路径')
        if not isinstance(digest, str) or not HASH_RE.match(digest):
            raise ValueError('images.sha256 必须为小写sha256')
        if digest in names:
            raise ValueError('发布证明图片重复；顺序与去重必须由调用方决定')
        names.add(digest)
    expires = document['expires_at']
    if type(expires) not in (int, float) or not math.isfinite(expires):
        raise ValueError('发布证明 expires_at 必须是UTC epoch秒')
    now = time.time()
    if expires <= now:
        raise PermissionError('发布证明已过期；重新审稿签发')
    if document.get('review_document_id') and expires > now + 900:
        raise ValueError('网页授权有效期不得超过15分钟')
    if document.get('review_document_id') and document.get('intent') != 'preview':
        issued = document.get('review_issued_at')
        if type(issued) not in (int, float) or not math.isfinite(issued) or not now-900 < issued <= now+5 or not issued < expires <= issued+900:
            raise ValueError('网页发布必须绑定有效的审稿点击时间')

    if expires > now + 86400:
        raise ValueError('发布证明有效期不得超过24小时')
    if seen is not None:
        if signature in seen:
            raise PermissionError('发布证明已被使用；不得重放')
    return document, signature


def sign(state, document):
    """Sign one review request. Used by the Mac publisher side and by tests."""
    text = json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    payload = base64.urlsafe_b64encode(text.encode('utf-8')).decode('ascii').rstrip('=')
    key = load_key(state)
    signature = hmac.new(key, payload.encode('ascii'), hashlib.sha256).hexdigest()
    return {'payload': payload, 'signature': signature}
