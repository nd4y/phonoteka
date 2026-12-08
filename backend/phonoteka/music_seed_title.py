"""Explicitly correct titles in already installed, unpublished FLAC seed files."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from uuid import uuid4

from phonoteka import intake, media, music_sync as sync, source_title_restore


CONTRACT = 'music-seed-title-restore-v1'
RECEIPT = 'source-title-restore-v1'
MAX_ITEMS = 50
MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
OPERATION = re.compile(r'[0-9a-f]{32}')


def matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def load(path, expected=None):
    with media._file(path) as stream:
        raw = stream.read(MAX_DOCUMENT_BYTES + 1)
    if len(raw) > MAX_DOCUMENT_BYTES or (expected and hashlib.sha256(raw).hexdigest() != expected):
        raise sync.Deferred('seed_document_revision_conflict')
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise sync.Deferred('invalid_seed_document')
    return result


@dataclass(frozen=True)
class Item:
    track_id: str
    job_id: str
    work_sha256: str
    path: str
    seed_sha256: str


@dataclass(frozen=True)
class Evidence:
    operation_id: str
    title: str
    protected_sha256: str
    audio_identity: str


def plan(delivery, request_path, seed_path):
    request = load(request_path)
    if set(request) != {'contract', 'initial_ledger_sha256', 'items'} or request['contract'] != CONTRACT:
        raise sync.Deferred('invalid_seed_title_request')
    digest = request['initial_ledger_sha256']
    if not matches(digest, sync.HEX) or not isinstance(request['items'], list) or not 1 <= len(request['items']) <= MAX_ITEMS:
        raise sync.Deferred('invalid_seed_title_request')
    seed = load(seed_path, digest)
    if (seed.get('schema') != 1 or seed.get('delivered_count') != 0 or seed.get('pending') is not None
            or seed.get('conflicts') != {} or not isinstance(seed.get('tracks'), dict)
            or not matches(seed.get('seed_snapshot_sha256'), sync.HEX)
            or seed['seed_snapshot_sha256'] != delivery.state.get('seed_snapshot_sha256')):
        raise sync.Deferred('seed_snapshot_conflict')
    items = []
    for raw in request['items']:
        if (not isinstance(raw, dict) or set(raw) != {'track_id', 'job_id', 'work_sha256', 'path', 'seed_sha256'}
                or not all(matches(raw[key], sync.ID) for key in ('track_id', 'job_id'))
                or not all(matches(raw[key], sync.HEX) for key in ('work_sha256', 'seed_sha256'))
                or not isinstance(raw['path'], str) or sync.relative_path(raw['path']).suffix.lower() != '.flac'):
            raise sync.Deferred('invalid_seed_title_item')
        item = Item(**raw)
        if seed['tracks'].get(item.track_id) != {'path': item.path, 'sha256': item.seed_sha256}:
            raise sync.Deferred('seed_snapshot_conflict')
        items.append(item)
    if len({item.track_id for item in items}) != len(items):
        raise sync.Deferred('duplicate_seed_title_item')
    return items


def evidence(delivery, item):
    catalogue = delivery.catalogue
    job = catalogue.job(item.job_id, fresh=True)
    if job.get('id') != item.job_id or job.get('kind') != 'apply' or job.get('state') not in sync.SETTLED:
        raise sync.Deferred('source_title_apply_not_settled')
    results = [result for result in job.get('results', []) if result.get('track_id') == item.track_id]
    if len(results) != 1 or results[0].get('item_state') != 'succeeded':
        raise sync.Deferred('source_title_apply_not_settled')
    result = results[0]
    receipt = result.get('source_title_restore') or {}
    if (not isinstance(receipt, dict) or receipt.get('contract') != RECEIPT
            or receipt.get('after_sha256') != item.work_sha256
            or result.get('sha256', result.get('after_sha256')) != item.work_sha256
            or not all(matches(receipt.get(key), sync.HEX) for key in
                       ('source_sha256', 'before_sha256', 'after_sha256', 'audio_identity', 'protected_sha256'))
            or receipt['before_sha256'] == receipt['after_sha256']
            or not matches(result.get('operation_id'), OPERATION)):
        raise sync.Deferred('invalid_source_title_apply_receipt')
    track = catalogue.get('/api/tracks/' + item.track_id)
    titles = (track.get('tag_values') or {}).get('title')
    classification = track.get('recording_classification') or {}
    relative_path = track.get('relative_path')
    if (track.get('id') != item.track_id or track.get('sha256') != item.work_sha256 or track.get('format') != 'flac'
            or track.get('publication') is not None or track.get('cue_album_image') or track.get('possible_mix') is not True
            or not isinstance(relative_path, str) or not relative_path
            or classification.get('origin') != 'segment_conflict' or classification.get('kind') != 'possible_mix'
            or classification.get('input_sha256') != item.work_sha256
            or not isinstance(titles, list) or len(titles) != 1 or not isinstance(titles[0], str)
            or not titles[0].strip() or len(titles[0]) > 4096 or '\x00' in titles[0]):
        raise sync.Deferred('seed_title_work_revision_conflict')
    ready_path = sync.relative_path(intake.publication_relative(relative_path, track))
    if ready_path.suffix.lower() != '.flac' or sync.stamp(delivery.ready / ready_path) is not None:
        raise sync.Deferred('seed_title_ready_already_exists')
    return Evidence(result['operation_id'], titles[0], receipt['protected_sha256'], receipt['audio_identity'])


def validate_target(delivery, item, proof):
    before = delivery.state['tracks'].get(item.track_id) or {}
    target = delivery.target(item.path)
    actual, target_stamp = sync.stable_hash(target)
    if (before.get('effect') == CONTRACT and before.get('job_id') == item.job_id
            and before.get('publication_id') == proof.operation_id and before.get('path') == item.path
            and actual == before.get('sha256') and target_stamp is not None):
        return target, None  # A previous invocation already verified and committed it.
    if (before != {'path': item.path, 'sha256': item.seed_sha256} or actual != item.seed_sha256
            or item.track_id in delivery.state['queue'] or item.track_id in delivery.state['conflicts']):
        raise sync.Deferred('seed_music_revision_conflict')
    return target, target_stamp


def copy_stage(source, staged):
    with sync.music_file(source) as stream, media._directory(staged.parent) as parent:
        fd = os.open(staged.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        with os.fdopen(fd, 'wb') as output:
            shutil.copyfileobj(stream, output, 1024 * 1024)


def native_title(path, proof):
    audio = media._load_audio(path)
    if not isinstance(audio, media.FLAC):
        raise sync.Deferred('seed_music_invalid_flac')
    if (source_title_restore.protected_sha256(path) != proof.protected_sha256
            or media.audio_identity(path) != proof.audio_identity):
        raise sync.Deferred('seed_music_protected_content_conflict')
    return list(audio.get('title', []))


def restore_item(delivery, item, proof):
    delivery.check_root()
    target, target_stamp = validate_target(delivery, item, proof)
    if target_stamp is None:
        return False
    available = os.statvfs(delivery.music)
    if available.f_bavail * available.f_frsize < target_stamp[2] + 1024**3:
        raise sync.Deferred('music_space_low')
    media._make_directory(delivery.stage)
    if delivery.stage.stat().st_dev != delivery.music.stat().st_dev:
        raise sync.Deferred('staging_mount_changed')
    staged = delivery.stage / (uuid4().hex + '.tmp')
    retained = False
    try:
        copy_stage(target, staged)
        if media.sha256_file(staged) != item.seed_sha256 or sync.stamp(target) != target_stamp:
            raise sync.Deferred('seed_music_revision_conflict')
        titles = native_title(staged, proof)
        if len(titles) != 1 or titles[0] == proof.title:
            raise sync.Deferred('seed_music_title_conflict')
        media._edit(staged, {'title': proof.title}, None, None)
        if native_title(staged, proof) != [proof.title]:
            raise sync.Deferred('seed_music_title_verification_failed')
        sync.preserve_music_access(target, staged, target_stamp)
        staged_sha, staged_stamp = sync.stable_hash(staged)
        if staged_stamp is None or staged_sha == item.seed_sha256:
            raise sync.Deferred('seed_music_title_verification_failed')
        delivery.check_root()
        if (evidence(delivery, item) != proof or delivery.target(item.path) != target
                or sync.stamp(target) != target_stamp):
            raise sync.Deferred('seed_music_revision_conflict')
        pending = {'track_id': item.track_id, 'path': item.path, 'before': item.seed_sha256, 'after': staged_sha,
                   'staged': staged.name, 'publication_id': proof.operation_id, 'job_id': item.job_id, 'effect': CONTRACT}
        retained = True  # The shared commit may have journaled or exchanged the files before raising.
        delivery.commit_staged(pending, target, staged, target_stamp, staged_stamp)
        committed = delivery.state['tracks'][item.track_id]
        if committed.get('effect') != CONTRACT or committed.get('sha256') != staged_sha:
            raise sync.Deferred('seed_music_commit_not_verified')
        return True
    finally:
        if not retained:
            with media._directory(delivery.stage) as parent:
                try:
                    os.unlink(staged.name, dir_fd=parent)
                except FileNotFoundError:
                    pass


def restore(delivery, request_path: Path, seed_path: Path):
    """Run under the normal Music writer lock, with no new polling or promotions."""
    delivery.check_root()
    items = plan(delivery, request_path, seed_path)
    pending = delivery.state['pending']
    if pending:
        if (pending.get('effect') != CONTRACT or not any(item.track_id == pending.get('track_id')
                and item.job_id == pending.get('job_id') and item.path == pending.get('path')
                and item.seed_sha256 == pending.get('before') for item in items)):
            raise sync.Deferred('seed_music_unrelated_pending_transaction')
        delivery.reconcile_pending()
    prepared = [(item, evidence(delivery, item)) for item in items]
    for item, proof in prepared:
        validate_target(delivery, item, proof)
    restored = sum(restore_item(delivery, item, proof) for item, proof in prepared)
    return {'operation': CONTRACT, 'requested': len(prepared), 'restored': restored,
            'already_restored': len(prepared) - restored}
