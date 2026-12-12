"""From a synthetic MusicBrainz/CAA lookup to the actual per-field write plan."""
import asyncio
import json
from dataclasses import replace

import pytest

from phonoteka import catalog_recovery, confirmed_fields, db, evidence_recovery, input_readiness
from test_backend import seed, settings
from test_catalog_recovery import Catalogue, ISRC, RID, TAGS
from test_media import cover_bytes
from test_provider_policy import grant


@pytest.fixture
def library(settings):
    config = replace(settings, read_only=False, storage_verified=True, input_grace_seconds=0)
    db.initialize(config.db_path)
    track, revision = seed(config)
    with db.transaction(config.db_path) as conn:
        grant(conn, 'coverartarchive', 'cover')
        row = conn.execute('SELECT * FROM tracks WHERE id=?', (track,)).fetchone()
        stat = (config.work_root / row['relative_path']).stat()
        meta = json.loads(row['metadata'])
        meta.update(duration=75, size=stat.st_size, mtime_ns=stat.st_mtime_ns,
                    tags={**TAGS, 'tracknumber': '1', 'musicbrainz_trackid': [RID]},
                    audit={'state': 'passed', 'sha256': revision, 'profile': 'full_decode_all_audio_streams',
                           'audio_identity': 'd' * 64}, slot_inventory={'inventory_sha256': 'b' * 64})
        meta['input_readiness'] = {'contract': input_readiness.CONTRACT, 'signature': input_readiness.signature(meta),
                                   'first_observed_at': 1., 'confirmations': 2}
        catalog = Catalogue(count=2)
        catalog.fronts = dict.fromkeys(catalog.ids, cover_bytes())
        yield config, conn, track, meta, catalog


def lookup(library, *, existing=None):
    _, conn, track, meta, catalog = library
    conn.execute('UPDATE tracks SET metadata=? WHERE id=?', (db.encode(meta), track))
    row = conn.execute('SELECT * FROM tracks WHERE id=?', (track,)).fetchone()
    analysis = {'input_sha256': row['sha256'], 'state': 'candidates', 'candidates': existing or [], 'sources': []}
    result = asyncio.run(catalog_recovery.discover(catalog, RID, meta, lambda: None, isrc=ISRC))
    status = evidence_recovery.index_release(conn, row, meta, analysis, result)
    return status, row, analysis


def plan(library, row, analysis):
    config, conn, track, _, _ = library
    conn.execute('INSERT OR REPLACE INTO analyses VALUES(?,?,?,?)',
                 (track, analysis['input_sha256'], db.encode(analysis), db.utcnow()))
    return confirmed_fields.evaluate(config, conn, row, {'auth_epoch': 1})


@pytest.mark.parametrize('already_tagged', [False, True])
def test_confirmed_recording_and_identical_fronts_fill_only_empty_fields(library, already_tagged):
    _, conn, _, meta, catalog = library
    if already_tagged:
        meta['tags']['album'] = ['Example Album']
    status, row, analysis = lookup(library)
    assert status == 'front_found'
    recording, release, covers = evidence_recovery.verified(conn, row, meta, analysis)
    assert recording['recording_id'] == RID
    assert release['tags']['album'] == 'Example Album'
    assert [image['release_id'] for image in covers] == catalog.ids
    assert 'data:image/' not in db.encode(analysis['catalog_recovery'])
    result = plan(library, row, analysis)
    expected = {'cover'} if already_tagged else {'album', 'cover'}
    assert result['ready'] and not result['blocked']
    assert {change['field'] for change in result['changes']} == expected
    payload = result['_payload']
    # Consensus on title and artwork proves neither a date nor a unique edition ID.
    assert payload['tags'] == ({} if already_tagged else {'album': 'Example Album'})
    assert payload['cover'] == covers[0]['cover']
    assert set(payload['field_sources']) == expected
    assert payload['slot_selection']['cover_slot_id'] == 'new'


@pytest.mark.parametrize('second_front', [None, 'blue'])
def test_album_survives_missing_or_disagreeing_fronts(library, second_front):
    _, conn, _, meta, catalog = library
    catalog.fronts[catalog.ids[1]] = cover_bytes(second_front) if second_front else None
    status, row, analysis = lookup(library)
    assert status == 'album_found'
    assert evidence_recovery.verified(conn, row, meta, analysis)[2] == []
    result = plan(library, row, analysis)
    assert result['ready'] and result['_payload']['tags'] == {'album': 'Example Album'}
    assert [c['field'] for c in result['changes']] == ['album']
    assert 'cover' not in result['_payload']


@pytest.mark.parametrize('scenario', ['isrc_only', 'different_albums', 'stored_conflict'])
def test_lookup_without_a_bound_consensus_cannot_write(library, scenario):
    _, conn, _, meta, catalog = library
    existing = []
    if scenario == 'isrc_only':
        del meta['tags']['musicbrainz_trackid']
        expected = 'edition_candidate'
    elif scenario == 'different_albums':
        catalog.entries[1]['title'] = 'Another Album'
        expected = 'edition_unconfirmed'
    else:
        existing = [{'id': 'mb-release:' + catalog.ids[0], 'provider': 'musicbrainz', 'kind': 'metadata',
                     'release_id': catalog.ids[0], 'tags': {'album': 'Earlier Choice'}}]
        expected = 'reference_conflict'
    status, row, analysis = lookup(library, existing=existing)
    assert status == expected
    assert evidence_recovery.verified(conn, row, meta, analysis) is None
    result = plan(library, row, analysis)
    assert not result['blocked'] and not result['ready'] and not result['changes']
    assert not result['_payload']['tags'] and 'cover' not in result['_payload']


@pytest.mark.parametrize('change', ['revision', 'candidate', 'incomplete', 'expired_rights', 'fingerprint_conflict'])
def test_replay_revalidates_file_candidates_and_permissions(library, change):
    _, conn, _, meta, _ = library
    status, row, analysis = lookup(library)
    assert status == 'front_found'
    assert evidence_recovery.verified(conn, row, meta, analysis)
    if change == 'revision':
        analysis['catalog_recovery']['revision'] = 'e' * 64
    elif change == 'candidate':
        next(c for c in analysis['candidates'] if c.get('cover'))['cover'] = 'data:image/png;base64,YQ=='
    elif change == 'incomplete':
        del analysis['catalog_recovery']['covers']
    elif change == 'expired_rights':
        grant(conn, 'coverartarchive', 'cover', allow_embed=False)
    else:
        analysis['candidates'].append({'id': 'acoustid:other', 'provider': 'acoustid', 'kind': 'metadata',
                                       'identification': 'audio_fingerprint', 'match': {'state': 'fingerprint_match'},
                                       'tags': {'title': 'Another Piece', 'artist': TAGS['artist']}})
    assert evidence_recovery.verified(conn, row, meta, analysis) is None
    result = plan(library, row, analysis)
    assert not result['ready'] and not result['changes']
