from dataclasses import replace
from io import BytesIO
import json

from fastapi.testclient import TestClient
from mutagen.flac import FLAC, Picture
from PIL import Image
import pytest

from phonoteka import db, media, provider_policy, recording_review, source_title_restore
from phonoteka.app import create_app
from test_backend import authenticated, drain, job, settings, synthetic


@pytest.fixture
def library(settings):
    config = replace(settings, read_only=False, storage_verified=True)
    with TestClient(create_app(config), base_url=config.app_url) as client:
        headers = authenticated(client, config)
        work = synthetic(config)
        source = config.source_root / work.name
        original_title = 'L’Amour d’une Sœur – Édition'
        original = FLAC(source)
        original['title'] = original_title
        original.save()
        edited = FLAC(work)
        edited['title'] = "L'Amour d'une Soeur - Edition"
        edited['genre'] = ['Enregistré', 'Original']
        edited['lyrics'] = '[00:00.00]Première ligne'
        edited['custom_field'] = ['Keep this exactly']
        picture = Picture()
        image = BytesIO()
        Image.new('RGB', (12, 12), 'blue').save(image, 'PNG')
        picture.type, picture.mime, picture.width, picture.height = 3, 'image/png', 12, 12
        picture.data = image.getvalue()
        edited.add_picture(picture)
        edited.save()
        job(client, headers, 'scan')
        drain(config)
        with db.transaction(config.db_path) as conn:
            row = conn.execute('SELECT * FROM tracks WHERE relative_path=?', (work.name,)).fetchone()
            metadata = recording_review.annotate(json.loads(row['metadata']), row['sha256'], True)
            conn.execute("UPDATE tracks SET metadata=?, status='needs_review' WHERE id=?",
                         (db.encode(metadata), row['id']))
        revisions = {'work_sha256': row['sha256'], 'source_sha256': media.sha256_file(source)}
        yield config, client, headers, work, source, original_title, row['id'], revisions


@pytest.mark.parametrize('machine_conflict', [True, False])
def test_verified_original_title_leaves_recording_and_other_flac_content_unchanged(library, machine_conflict):
    config, client, headers, work, source, original_title, track_id, revisions = library
    untouched_provenance = {'origin': 'preexisting', 'provider': 'local'}
    old_usage = {**provider_policy.defaults('shazam', 'metadata'), 'origin': 'provider_acquired'}
    diagnostic = db.encode({'tags': {}, 'sources': [{
        'kind': 'metadata', 'provider': 'local',
        'usage': {**untouched_provenance, 'data_type': 'metadata'},
    }]})
    with db.transaction(config.db_path) as conn:
        row = conn.execute('SELECT metadata FROM tracks WHERE id=?', (track_id,)).fetchone()
        metadata = json.loads(row['metadata'])
        if not machine_conflict:
            metadata.pop('recording_classification')
            metadata.pop('possible_mix')
            recording_review.annotate(metadata, revisions['work_sha256'], False)
        metadata['usage_provenance'] = {'title': {'usage': old_usage}, 'genre': untouched_provenance}
        conn.execute('UPDATE tracks SET metadata=?,status=? WHERE id=?',
                     (db.encode(metadata), 'needs_review' if machine_conflict else 'indexed', track_id))
        conn.execute('INSERT INTO proposals VALUES(?,?,?,?,?)',
                     ('diagnostic', track_id, revisions['work_sha256'], diagnostic, db.utcnow()))
    ordinary = client.post(f'/api/tracks/{track_id}/proposal',
                           json={'tags': {'title': original_title}},
                           headers={**headers, 'If-Match': revisions['work_sha256']})
    assert ordinary.status_code == 409 and ordinary.json()['code'] == 'provider_policy_denied'
    before = client.get(f'/api/tracks/{track_id}').json()
    protected = source_title_restore.protected_sha256(work)
    audio = media.audio_identity(work)
    queued = job(client, headers, 'apply', [track_id], {source_title_restore.PARAM: {track_id: revisions}},
                 key='restore-original-title')
    drain(config)
    detail = client.get(f'/api/jobs/{queued["id"]}').json()
    assert detail['state'] == 'succeeded', detail
    result, = detail['results']
    reopened = client.get(f'/api/tracks/{track_id}').json()
    assert FLAC(work)['title'] == [original_title]
    assert source_title_restore.protected_sha256(work) == protected
    assert media.audio_identity(work) == audio
    assert media.sha256_file(source) == revisions['source_sha256']
    assert reopened['sha256'] == media.sha256_file(work)
    assert reopened['status'] == ('needs_review' if machine_conflict else 'accepted')
    assert reopened['possible_mix'] is machine_conflict
    if machine_conflict:
        assert not reopened['can_write']
        assert reopened['recording_classification'] == {**before['recording_classification'], 'input_sha256': reopened['sha256']}
    expected_receipt = {
        'contract': source_title_restore.CONTRACT, 'source_sha256': revisions['source_sha256'],
        'before_sha256': revisions['work_sha256'], 'after_sha256': reopened['sha256'],
        'audio_identity': audio, 'protected_sha256': protected,
    }
    assert result[source_title_restore.ITEM] == expected_receipt
    history = db.fetchone(config.db_path, 'SELECT * FROM history WHERE id=?', (result['operation_id'],))
    recorded = json.loads(history['details'])
    assert recorded[source_title_restore.ITEM] == expected_receipt
    assert recorded['usage_after']['title']['origin'] == 'preexisting'
    assert recorded['usage_after']['title']['source_sha256'] == revisions['source_sha256']
    assert recorded['usage_after']['genre'] == untouched_provenance
    assert db.fetchone(config.db_path, "SELECT payload FROM proposals WHERE id='diagnostic'")['payload'] == diagnostic
    assert not db.fetchone(config.db_path, "SELECT 1 FROM jobs WHERE kind='publish'")
    assert not (config.publication_root / 'Ready' / work.name).exists()
    replay = job(client, headers, 'apply', [track_id], {source_title_restore.PARAM: {track_id: revisions}},
                 key='restore-original-title')
    assert replay['id'] == queued['id']


def test_restore_requires_the_pinned_archive_and_does_not_change_work_on_failure(library):
    config, client, headers, work, source, _, track_id, revisions = library
    queued = job(client, headers, 'apply', [track_id], {source_title_restore.PARAM: {track_id: revisions}})
    changed = FLAC(source)
    changed['title'] = 'Different source revision'
    changed.save()
    drain(config)
    detail = client.get(f'/api/jobs/{queued["id"]}').json()
    assert detail['results'][0]['item_state'] == 'conflict'
    assert media.sha256_file(work) == revisions['work_sha256']
    assert not db.fetchone(config.db_path, 'SELECT 1 FROM history WHERE job_id=?', (queued['id'],))


def test_restore_keeps_generic_apply_and_publish_guards_and_protects_drafts(library):
    config, client, headers, work, _, _, track_id, revisions = library
    params = {source_title_restore.PARAM: {track_id: revisions}}
    for kind in ('apply', 'publish'):
        denied = client.post('/api/jobs', json={'kind': kind, 'track_ids': [track_id]},
                             headers={**headers, 'Idempotency-Key': kind + '-existing-guard'})
        assert denied.status_code == 409
        assert denied.json()['code'] == 'possible_mix_requires_manual_review'
    for params_invalid in ({**params, 'proposal_id': 'arbitrary'}, {
        source_title_restore.PARAM: {track_id: {**revisions, 'title': 'Arbitrary override'}},
    }):
        denied = client.post('/api/jobs', json={'kind': 'apply', 'track_ids': [track_id], 'params': params_invalid},
                             headers={**headers, 'Idempotency-Key': 'invalid-override'})
        assert denied.status_code == 422
    draft = db.encode({'tags': {'album': 'Unrelated pending album'}})
    with db.transaction(config.db_path) as conn:
        conn.execute('INSERT INTO proposals VALUES(?,?,?,?,?)',
                     ('pending', track_id, revisions['work_sha256'], draft, db.utcnow()))
    deferred = client.post('/api/jobs', json={'kind': 'apply', 'track_ids': [track_id], 'params': params},
                           headers={**headers, 'Idempotency-Key': 'restore-with-pending-draft'})
    assert deferred.status_code == 409
    assert deferred.json()['code'] == 'source_title_restore_draft_pending'
    assert media.sha256_file(work) == revisions['work_sha256']
    assert db.fetchone(config.db_path, "SELECT payload FROM proposals WHERE id='pending'")['payload'] == draft


def test_restore_cannot_override_a_locked_title(library):
    config, client, headers, work, _, _, track_id, revisions = library
    locked = client.put(f'/api/tracks/{track_id}/policy', json={'fields': ['title'], 'base_version': 0},
                        headers={**headers, 'If-Match': revisions['work_sha256']})
    assert locked.status_code == 200, locked.text
    queued = job(client, headers, 'apply', [track_id], {source_title_restore.PARAM: {track_id: revisions}})
    drain(config)
    detail = client.get(f'/api/jobs/{queued["id"]}').json()
    assert detail['results'][0]['code'] == 'field_locked'
    assert media.sha256_file(work) == revisions['work_sha256']
