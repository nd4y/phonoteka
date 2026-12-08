"""Restore an archive-backed FLAC title without resolving the audio review."""

import hashlib
import json
from pathlib import Path

from mutagen.flac import FLAC

from . import db, field_policy, media, provider_policy, recording_review


PARAM = 'restore_source_titles'
ITEM = 'source_title_restore'
CONTRACT = 'source-title-restore-v1'
DRAFT_STATE = {'lyrics_document', 'slot_selection', 'artwork_transform', 'album_gain', 'release_review_id',
               'release_review_version', 'album_batch', 'batch_id'}


def request_members(kind, params, track_ids):
    members = params[PARAM]
    if (kind != 'apply' or set(params) != {PARAM} or not isinstance(members, dict)
            or not 1 <= len(members) <= 200 or len(track_ids) != len(members)
            or set(track_ids) != set(members)):
        raise media.MediaError('invalid_source_title_restore', 'Выберите от 1 до 200 записей и их исходные ревизии')
    for revisions in members.values():
        if (not isinstance(revisions, dict) or set(revisions) != {'work_sha256', 'source_sha256'}
                or any(not isinstance(value, str) or not media._SHA.fullmatch(value) for value in revisions.values())):
            raise media.MediaError('invalid_source_title_restore', 'Нужны SHA-256 рабочей и исходной версий')
    return members


def _require_eligible(conn, row, revisions):
    if row['sha256'] != revisions['work_sha256']:
        raise media.MediaError('revision_conflict', 'Рабочая ревизия изменилась после сверки')
    metadata = json.loads(row['metadata'])
    excluded_mix = (recording_review.possible_mix(metadata, row['sha256'])
                    and not recording_review.recognition_conflict(metadata, row['sha256']))
    if (excluded_mix or row['status'] in {'missing', 'error', 'conflict'} or metadata.get('input_error')
            or metadata.get('critical_conflicts') or metadata.get('cue_album_image')
            or metadata.get('format') != 'flac' or not metadata.get('write_supported')):
        raise media.MediaError('source_title_restore_ineligible',
                               'Для восстановления нужен FLAC без подтверждённого или неопределённого микса')
    pending = conn.execute('SELECT payload FROM proposals WHERE track_id=? AND input_sha256=?',
                           (row['id'], row['sha256']))
    for proposal in pending:
        payload = json.loads(proposal['payload'])
        if field_policy.payload_values(payload) or any(payload.get(key) for key in DRAFT_STATE):
            raise media.MediaError('source_title_restore_draft_pending', 'Для этой версии есть сохранённое предложение')
    return recording_review.decision(metadata, row['sha256'])


def freeze(conn, row, revisions):
    decision = _require_eligible(conn, row, revisions)
    return {**revisions, 'classification': decision}


def assert_current(conn, row, frozen):
    if _require_eligible(conn, row, frozen) != frozen['classification']:
        raise media.MediaError('conflict', 'Результат распознавания изменился после сверки исходного тега')


def unchanged_fields_row(row):
    metadata = json.loads(row['metadata'])
    provenance = metadata.get('usage_provenance', {})
    metadata['usage_provenance'] = {field: usage for field, usage in provenance.items() if field != 'title'}
    return dict(row, metadata=db.encode(metadata))


def title_provenance(title_values, frozen):
    usage = {'origin': 'preexisting', 'provider': 'local', 'data_type': 'metadata'}
    return {**usage, 'usage': usage, 'source_sha256': frozen['source_sha256'],
            'value_sha256': provider_policy.digest(title_values), 'license_verified': False}


def _archive_title(path):
    with media._file(path) as stream:
        original = media._load_audio(stream)
    values = original.get('title', []) if isinstance(original, FLAC) else []
    if len(values) != 1 or not values[0].strip() or len(values[0]) > 4096 or '\x00' in values[0]:
        raise media.MediaError('source_title_restore_invalid_title', 'В исходном FLAC нужен один непустой тег TITLE')
    return values[0]


def verified_payload(settings, row, frozen):
    relative = Path(row['relative_path'])
    if relative.is_absolute() or not relative.parts or '..' in relative.parts:
        raise media.MediaError('unsafe_path', 'Недопустимый путь рабочей записи')
    source = media._validate(settings.source_root / relative, settings.roots)
    work = media._validate(settings.work_root / relative, settings.roots, write=True)
    media._expect(source, frozen['source_sha256'])
    media._expect(work, frozen['work_sha256'])
    title = _archive_title(source)
    if title == _archive_title(work):
        raise media.MediaError('source_title_restore_unchanged', 'В рабочем файле уже сохранён исходный TITLE')
    if media.audio_identity(source) != media.audio_identity(work):
        raise media.MediaError('source_title_restore_audio_mismatch', 'Аудиопакеты исходной и рабочей версий различаются')
    media._expect(source, frozen['source_sha256'])
    return {'tags': {'title': title}, 'field_sources': {'title': title_provenance([title], frozen)}}


def protected_sha256(path):
    contents = media._untouched_signature(path, {'title': ''}, None, None)
    return hashlib.sha256(db.encode(contents).encode('utf-8')).hexdigest()


def receipt(path, frozen, result):
    if (frozen['work_sha256'] != result.get('before_sha256')
            or not media._SHA.fullmatch(result.get('audio_identity') or '')):
        raise media.MediaError('conflict', 'Журнал записи не подтверждает исходную ревизию и аудиопакеты')
    media._expect(path, result['after_sha256'])
    return {'contract': CONTRACT, 'source_sha256': frozen['source_sha256'],
            'before_sha256': result['before_sha256'], 'after_sha256': result['after_sha256'],
            'audio_identity': result['audio_identity'], 'protected_sha256': protected_sha256(path)}
