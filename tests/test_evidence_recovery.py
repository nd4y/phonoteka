"""A follow-up is scoped to the original successful rows, not the current directory."""
import json
from dataclasses import replace

import pytest

from phonoteka import db, media
from phonoteka import evidence_recovery as recovery
from phonoteka.providers import lyric_candidate
from test_audio_check import report, settings as audio_settings
from test_backend import drain
from test_collection_evidence import allow_folder_check, _expired_reference_with_words, _save_word_receipt
from test_confirmed_fields import library
from test_provider_policy import grant


@pytest.fixture
def settings(tmp_path):
    return replace(audio_settings.__wrapped__(tmp_path), external_metadata=True)


def seed(report):
    cfg, client, headers, tid, sha, path, base = report
    url = base.removesuffix('audio-check') + 'evidence'
    allow_folder_check(cfg)
    job_id = client.post(url, headers=headers).json()['job_id']
    drain(cfg)
    with db.transaction(cfg.db_path) as conn:
        conn.execute("UPDATE tracks SET metadata=json_set(metadata,'$.duration',12) WHERE id=?", (tid,))
        analysis = _expired_reference_with_words(conn, tid, sha)
        _save_word_receipt(conn, tid, sha)
        conn.execute('UPDATE analyses SET payload=? WHERE track_id=?', (db.encode(analysis), tid))
        conn.execute("UPDATE job_items SET result=? WHERE job_id=? AND item_key=?",
                     (db.encode({'group':'cover','outcome':'no_front','revision':sha}),job_id,tid))
    return url


def preview(client, url):
    result = client.get(url + '/recovery')
    assert result.status_code == 200, result.text
    plan = result.json()
    assert plan['tracks'] == plan['timings'] == 1 and not plan['albums'], plan
    return {k:plan[k] for k in ('round','token')}


def test_recovery_is_bound_to_analysis_and_exclusions(report):
    cfg, client, headers, tid, sha, path, _ = report
    url = seed(report)
    plan = preview(client, url)
    assert client.get(url + '/recovered').status_code == 409
    assert not client.get(url + '/recovery?exclude_artist=ARTIST').json()['tracks']
    assert client.post(url + '/recovery', json=plan).status_code != 202
    swapped = {**plan,'exclude_artist':'Artist'}
    assert client.post(url + '/recovery', headers=headers, json=swapped).status_code == 409
    with db.transaction(cfg.db_path) as conn:
        conn.execute("UPDATE analyses SET payload=json_set(payload,'$.custom',1) WHERE track_id=?", (tid,))
    assert client.post(url + '/recovery', headers=headers, json=plan).status_code == 409
    with db.transaction(cfg.db_path) as conn:
        conn.execute("UPDATE analyses SET payload=json_set(payload,'$.possible_mix',1) WHERE track_id=?", (tid,))
    assert not client.get(url + '/recovery').json()['tracks']
    assert media.sha256_file(path) == sha


@pytest.mark.parametrize('state', ['partial','reference_conflict','metadata_mismatch','source_unavailable',
                                    'reference_missing','no_synced_lyrics','evidence_changed'])
def test_refresh_uses_bound_transcript_and_never_writes_lyrics(report, monkeypatch, state):
    cfg, client, headers, tid, sha, path, _ = report
    url = seed(report)
    body = preview(client, url)
    calls = []

    async def lookup(self, query, duration, *, recovery_ids):
        calls.append(recovery_ids)
        assert duration == 12 and query['title']=='Original'
        if state == 'reference_missing':
            return []
        doc = {'id':123, 'trackName':'Original', 'artistName':'Artist','duration':duration,
               'instrumental':False,'syncedLyrics':'[00:00.10]Тихая река\n[00:01.20]Синие волны'}
        if state == 'metadata_mismatch':
            doc['duration'] += 11
        if state == 'no_synced_lyrics':
            doc['syncedLyrics'] = ''
        ref = lyric_candidate(doc,query,duration)
        if state == 'reference_conflict':
            return [ref,{**ref,'id':'lrclib:321','lrc':'[00:00.10]Другие слова'}]
        if state == 'source_unavailable':
            ref['search_incomplete'] = 'partial'
        return [ref]

    monkeypatch.setattr(recovery.Providers,'lyrics',lookup)
    first = client.post(url + '/recovery', headers=headers, json=body)
    assert first.status_code == 202, first.text
    assert client.post(url + '/recovery', headers=headers, json=body).json() == first.json()
    if state == 'evidence_changed':
        with db.transaction(cfg.db_path) as conn:
            grant(conn, allow_derived_analysis=False)
    drain(cfg)
    result = client.get(url).json()
    assert result['state']=='succeeded' and result['completed']==result['total']==1, result
    assert result['recovery'] and result['counts']=={'cover':{'no_front':1}, 'timing':{state:1}}, result
    assert calls == ([] if state=='evidence_changed' else [[123]])
    if state == 'partial':
        assert result['items'][0]['timing']['anchored']==1
        saved = json.loads(db.fetchone(cfg.db_path,'SELECT payload FROM analyses WHERE track_id=?',(tid,))['payload'])
        assert saved['candidates'][0]['lrc'] and not saved['candidates'][0]['timing_verified']
    assert not client.get(url + '/recovery').json()['tracks']
    assert client.get(url + '/recovered').json()=={'tokens':{},'covers':0,'albums':0}
    assert media.sha256_file(path)==sha



def test_preview_requires_both_unambiguous_album_and_current_publication_review(report, monkeypatch):
    from test_backend import accept_publication_review
    from test_catalog_recovery import Catalogue, RID, TAGS
    from test_media import cover_bytes
    cfg, client, headers, tid, sha, path, _ = report
    url = seed(report)
    catalog = Catalogue()
    job = client.get(url).json()['job_id']
    catalog.fronts[catalog.ids[0]] = cover_bytes()
    with db.transaction(cfg.db_path) as conn:
        row = conn.execute('SELECT * FROM tracks WHERE id=?',(tid,)).fetchone()
        meta = json.loads(row['metadata'])
        meta.update(duration=75, tags={**TAGS,'musicbrainz_trackid':RID})
        conn.execute('UPDATE tracks SET metadata=? WHERE id=?',(db.encode(meta),tid))
        conn.execute("UPDATE job_items SET result=json_set(result,'$.outcome','edition_unconfirmed') WHERE job_id=?",
                     (job,))

    async def release(self, key, metadata, authorize):
        return await recovery.catalog_recovery.discover(catalog, key['id'], metadata, authorize)

    async def none(self, *args, **kwargs):
        return []

    monkeypatch.setattr(recovery,'lookup_release',release)
    monkeypatch.setattr(recovery.Providers,'lyrics',none)
    info = client.get(url + '/recovery').json()
    assert info['albums'] == info['tracks'] == info['timings'] == 1
    response = client.post(url + '/recovery',headers=headers,json={k:info[k] for k in ('round','token')})
    assert response.status_code == 202
    drain(cfg)
    assert client.get(url).json()['counts']['cover']=={'front_found':1}
    assert not client.get(url + '/recovered').json()['tokens']
    accept_publication_review(client, headers, tid)
    result = client.get(url + '/recovered').json()
    assert result['albums'] == result['covers'] == 1 and list(result['tokens']) == [tid], result
    assert media.sha256_file(path) == sha
