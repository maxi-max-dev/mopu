"""Stable installation identity and the legacy per-job pin (old callers only)."""
import json
import logging
import re

from .public_config import publish_account_label

ACCOUNT_ID = re.compile(r'[A-Za-z0-9_.-]{1,80}')


def web_account(config, platform):
    policy = config.get('review_publisher') or {}
    ids = policy.get('account_ids') if isinstance(policy, dict) else None
    value = ids.get(platform) if isinstance(ids, dict) else None
    return value if isinstance(value, str) and ACCOUNT_ID.fullmatch(value) else None


def authorized_to_send(state, config, route, proof, profile):
    if proof.get('intent') == 'preview':
        return False
    if proof.get('review_document_id'):
        expected = web_account(config, route)
        label = publish_account_label(config)
        return bool(label and expected and expected == proof.get('review_account_id') == profile
                    and proof.get('platform') == route and proof.get('account') == label)
    try:
        policy = json.loads((state / 'review-publisher.enabled').read_text())
    except (OSError, ValueError):
        return False
    logging.getLogger(__name__).warning('DEPRECATED: review-publisher.enabled legacy per-job authorization')
    jobs = policy.get('authorized_jobs') if isinstance(policy, dict) else None
    return bool(isinstance(jobs, dict) and policy.get('mode') != 'review_click'
                and proof.get('job_id') and jobs.get(route) == proof['job_id'])
