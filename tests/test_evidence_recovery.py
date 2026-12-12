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
                                    'reference_missing','no_synced_lyrics','evidence_changed',
                                    'limited_reference','limited_search','limited_conflict','mixed_incomplete'])
def test_refresh_uses_bound_transcript_and_never_writes_lyrics(report, monkeypatch, state):
    cfg, client, headers, tid, sha, path, _ = report
    url = seed(report)
    body = preview(client, url)
    calls = []
    before = db.fetchone(cfg.db_path,'SELECT payload FROM analyses WHERE track_id=?',(tid,))['payload']

    async def lookup(self, query, duration, *, recovery_ids):
        calls.append(recovery_ids)
        assert duration == 12 and query['title']=='Original'
        if state == 'reference_missing':
            return []
        doc = {'id':123, 'trackName':'Original', 'artistName':'Artist','duration':duration,
               'instrumental':False,'syncedLyrics':'[00:00.10]Тихая река\n[00:01.20]Синие волны'}
        if state in ('metadata_mismatch','limited_search'):
            doc['duration'] += 11
        if state == 'limited_reference':
            # Even a perfect match against the bound audio cannot prove uniqueness.
            doc['syncedLyrics'] = '[00:00.10]Тихая река'
        if state == 'no_synced_lyrics':
            doc['syncedLyrics'] = ''
        ref = lyric_candidate(doc,query,duration)
        if state == 'reference_conflict':
            return [ref,{**ref,'id':'lrclib:321','lrc':'[00:00.10]Другие слова'}]
        if state == 'source_unavailable':
            ref['search_incomplete'] = 'partial'
        if state.startswith('limited_') or state == 'mixed_incomplete':
            ref['search_incomplete'] = 'search_truncated'
        if state == 'mixed_incomplete':
            return [ref, {**ref, 'id':'lrclib:321', 'search_incomplete':'invalid_response'}]
        if state == 'limited_conflict':
            return [ref, {**ref, 'id':'lrclib:321', 'lrc':'[00:00.10]Другие слова'}]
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
    expected = {'mixed_incomplete':'source_unavailable', 'limited_conflict':'reference_conflict'}.get(state,state)
    assert result['recovery'] and result['counts']=={'cover':{'no_front':1}, 'timing':{expected:1}}, result
    assert calls == ([] if state=='evidence_changed' else [[123]])
    receipt, = result['items']
    after = db.fetchone(cfg.db_path,'SELECT payload FROM analyses WHERE track_id=?',(tid,))['payload']
    if state == 'partial':
        assert receipt['timing']['anchored']==1
        saved = json.loads(after)
        assert saved['candidates'][0]['lrc'] and not saved['candidates'][0]['timing_verified']
    if state.startswith('limited_'):
        assert receipt['code'] == 'search_truncated' and receipt['limited_checked'] is True
    if state == 'limited_reference':
        assert receipt['timing']['anchored'] == receipt['timing']['lines'] == 1
        assert receipt['timing']['classification'] == 'consistent'
        assert receipt['timing']['line_details'][0]['matched_ms'] == 100
        candidate, = json.loads(after)['candidates']
        assert candidate['id'] == 'lrclib:123' and candidate['lrc'] == '[00:00.10]Тихая река'
        assert candidate['timing_verified'] is False and candidate['search_incomplete'] == 'search_truncated'
    if expected == 'source_unavailable':
        assert receipt['code'] == 'incomplete_search' and receipt['limited_checked'] is True
        assert 'timing' not in receipt
    if expected in ('limited_search','source_unavailable') or state == 'limited_conflict':
        assert after == before and not receipt.get('reference_ids')
    assert not client.get(url + '/recovery').json()['tracks']
    assert client.get(url + '/recovered').json()=={'tokens':{},'covers':0,'albums':0}
    _assert_no_acceptance(report)


def _assert_no_acceptance(report):
    cfg, client, _, tid, sha, path, _ = report
    entry, = client.get('/api/confirmed-fields/plan').json()['items']
    assert entry['track_id'] == tid and not entry['publication']['eligible']
    assert all(c['field'] in ('album','cover') for c in entry['changes'])
    assert not db.fetchone(cfg.db_path, 'SELECT 1 FROM proposals WHERE track_id=?', (tid,))
    assert not db.fetchone(cfg.db_path, 'SELECT 1 FROM history WHERE track_id=?', (tid,))
    track = db.fetchone(cfg.db_path, 'SELECT sha256,metadata FROM tracks WHERE id=?', (tid,))
    assert track['sha256'] == sha and not json.loads(track['metadata']).get('lrc')
    assert media.sha256_file(path)==sha



@pytest.mark.parametrize('legacy', [None, 'incomplete_search', 'retained_comparison'])
def test_preview_requires_both_unambiguous_album_and_current_publication_review(report, monkeypatch, legacy):
    from test_backend import accept_publication_review
    from test_catalog_recovery import Catalogue, RID, TAGS
    from test_media import cover_bytes
    cfg, client, headers, tid, sha, path, _ = report
    url = seed(report)
    catalog = Catalogue()
    job = client.get(url).json()['job_id']
    calls = []
    catalog.fronts[catalog.ids[0]] = cover_bytes()
    with db.transaction(cfg.db_path) as conn:
        row = conn.execute('SELECT * FROM tracks WHERE id=?',(tid,)).fetchone()
        meta = json.loads(row['metadata'])
        meta.update(duration=75, tags={**TAGS,'musicbrainz_trackid':RID})
        conn.execute('UPDATE tracks SET metadata=? WHERE id=?',(db.encode(meta),tid))
        conn.execute("UPDATE job_items SET result=json_set(result,'$.outcome','edition_unconfirmed') WHERE job_id=?",
                     (job,))

    async def release(self, key, metadata, authorize):
        calls.append('album')
        return await recovery.catalog_recovery.discover(catalog, key['id'], metadata, authorize)

    async def lyrics(self, query, duration, *, recovery_ids):
        calls.append('timing')
        if not legacy:
            return []
        doc = {'id':123, 'trackName':TAGS['title'], 'artistName':TAGS['artist'], 'duration':duration,
               'instrumental':False, 'syncedLyrics':'[00:00.10]Тихая река'}
        warning = 'invalid_response' if calls.count('timing') == 1 else 'search_truncated'
        return [{**lyric_candidate(doc, query, duration), 'search_incomplete':warning}]

    monkeypatch.setattr(recovery,'lookup_release',release)
    monkeypatch.setattr(recovery.Providers,'lyrics',lyrics)
    info = client.get(url + '/recovery').json()
    assert info['albums'] == info['tracks'] == info['timings'] == 1
    response = client.post(url + '/recovery',headers=headers,json={k:info[k] for k in ('round','token')})
    assert response.status_code == 202
    drain(cfg)
    assert client.get(url).json()['counts']['cover']=={'front_found':1}
    assert not client.get(url + '/recovered').json()['tokens']
    assert sorted(calls) == ['album', 'timing']
    if legacy:
        cover, = client.get(url + '?group=cover').json()['items']
        assert not client.get(url + '/recovery').json()['tracks']
        # Recreate the old receipt shape after an actual follow-up, preserving
        # its frozen selection, input revision and complete album evidence.
        with db.transaction(cfg.db_path) as conn:
            old = conn.execute('SELECT result FROM job_items WHERE job_id=? AND item_key=?', (job,tid)).fetchone()
            parts = recovery.ev.receipts(json.loads(old['result']))
            timing, = [part for part in parts if part['group']=='timing']
            assert timing.pop('limited_checked') is True and timing['recovery_checked'] is True
            assert timing['outcome']=='source_unavailable' and timing['code']=='incomplete_search'
            if legacy == 'retained_comparison':
                timing.pop('code')
                timing.update(outcome='partial', recovery_code='source_unavailable',
                              timing={'anchored':1, 'lines':2, 'coverage':.5, 'median_ms':100})
            conn.execute('UPDATE job_items SET result=? WHERE job_id=? AND item_key=?',
                         (db.encode(recovery.ev.pack_receipts(parts)),job,tid))
            conn.execute("UPDATE jobs SET payload=json_remove(payload,'$.recovery.limited_pass') WHERE id=?", (job,))
        body = preview(client, url)
        assert body['round'] == response.json()['round']
        with db.transaction(cfg.db_path) as conn:
            conn.execute('UPDATE tracks SET sha256=? WHERE id=?', ('a'*64,tid))
        assert not client.get(url + '/recovery').json()['tracks']
        assert client.post(url + '/recovery',headers=headers,json=body).status_code==409
        with db.transaction(cfg.db_path) as conn:
            conn.execute('UPDATE tracks SET sha256=? WHERE id=?', (sha,tid))
        assert preview(client,url) == body
        follow = client.post(url + '/recovery',headers=headers,json=body)
        assert follow.status_code == 202 and follow.json() == {'job_id':job,'round':body['round']+1}
        assert client.post(url + '/recovery',headers=headers,json=body).json() == follow.json()
        drain(cfg)
        result = client.get(url).json()
        assert result['state']=='succeeded' and result['completed']==result['total']==1
        assert result['counts']=={'cover':{'front_found':1}, 'timing':{'limited_reference':1}}, result
        assert result['items'][0]['limited_checked'] is True
        assert client.get(url + '?group=cover').json()['items'] == [cover]
        assert not client.get(url + '/recovery').json()['tracks']
        assert client.post(url + '/recovery',headers=headers,json=body).json() == follow.json()
        assert client.get(url).json()['state']=='succeeded'
        assert calls.count('timing')==2 and calls.count('album')==1
        assert not client.get(url + '/recovered').json()['tokens']
    _assert_no_acceptance(report)
    accept_publication_review(client, headers, tid)
    result = client.get(url + '/recovered').json()
    assert result['albums'] == result['covers'] == 1 and list(result['tokens']) == [tid], result
    entry, = client.get('/api/confirmed-fields/plan').json()['items']
    assert {c['field'] for c in entry['changes']} == {'cover','album'}
    assert media.sha256_file(path) == sha
