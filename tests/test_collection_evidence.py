import base64
from dataclasses import replace
import json
import uuid

import pytest

from phonoteka import collection_evidence as evidence, db, edition_artwork, enrichment_gaps, media
from phonoteka import preparation
from phonoteka.timing_comparison import summarize
from phonoteka.timing_comparison import recover_unique_lines
from test_audio_check import report, settings
from test_backend import drain
from test_confirmed_fields import library
from test_provider_policy import grant

RID='a41c0976-8770-488b-9f70-869949fcade6'
ED='46e015b7-53bd-4521-bade-b765a0f9fc12'


def allow_folder_check(cfg):
    with db.transaction(cfg.db_path) as conn:
        run = preparation.load(conn)
        run['autofill'] = True
        preparation.save(conn, run)


def test_signed_line_diagnostics_keep_missing_and_silent_rows_distinct():
    lines=[{'text':'intro','state':'anchored','original_ms':0,'start_ms':1400},
           {'text':'','state':'unaligned','original_ms':2000,'start_ms':None},
           {'text':'middle','state':'anchored','original_ms':4000,'start_ms':5300},
           {'text':'end','state':'anchored','original_ms':11000,'start_ms':12400}]
    result=summarize(lines)
    assert result['classification']=='constant_offset' and result['offset_ms']==1400
    assert [r['line'] for r in result['line_details']]==[1,3,4]
    assert result['line_details'][0]['reference_ms']==0 and 'intro' not in json.dumps(result)
    lines[-1].update(state='unaligned',start_ms=None)
    result=summarize(lines)
    assert result['classification']=='partial' and result['line_details'][-1]['delta_ms'] is None


def test_instrumental_needs_the_exact_performance_without_vocal_or_other_unmarked_works():
    meta={'tags':{'title':'Piece','artist':'Band'},'duration':100}
    rel={'type':'performance','target-type':'work','work':{'id':RID},'attributes':['instrumental']}
    doc={'id':RID,'artist-credit':[{'name':'Band'}],'title':'Piece','length':100000,'relations':[rel]}
    assert evidence.performance(doc,RID,meta)=='instrumental_confirmed'
    assert evidence.performance({**doc,'relations':[rel,{**rel,'attributes':[]}]},RID,meta)=='no_performance_evidence'
    assert evidence.performance({**doc,'relations':[rel,{'type':'vocal','target-type':'artist'}]},RID,meta)=='vocal_credit'
    assert evidence.performance({**doc,'title':'Another piece'},RID,meta)=='identity_conflict'
    assert not enrichment_gaps.verified_instrumental({'sha256':'new','instrumental_evidence':{'profile':evidence.PROFILE,'file_sha256':'old'}})


def test_line_recovery_ignores_reference_time_and_holds_repeated_occurrences():
    line={'text':'one two three','state':'unaligned','original_ms':12000,'start_ms':None}
    words=[{'word':s,'start':i,'end':i+.3,'probability':1} for i,s in enumerate(['one','two','three'])]
    found,=recover_unique_lines([line],words,20,False)
    assert found['recovered'] and found['start_ms']==0 and found['original_ms']==12000
    assert recover_unique_lines([line,line],words,20,False)==[line,line]
    repeated=words+[{**w,'start':w['start']+5,'end':w['end']+5} for w in words]
    assert recover_unique_lines([line],repeated,20,False)==[line]


def test_edition_requires_exhaustive_catalog_and_exact_release_slot():
    entry={'id':ED,'title':'One','status':'Official'}
    page={'releases':[entry],'release-count':1,'release-offset':0}
    assert edition_artwork.unique_edition(page,'One','')==ED
    assert edition_artwork.unique_edition({**page,'release-count':2},'One','') is None
    assert edition_artwork.unique_edition({**page,'releases':[entry,{**entry,'id':RID}],'release-count':2},'One','') is None
    ref={'title':'One','status':'Official','tracks':[{'slot':'1:2','disc':1,'position':2,'recording_id':RID,
          'release_track_id':ED,'artist':'Band','title':'Song','duration':100}]}
    meta={'tags':{'album':'One','artist':'Band','title':'Song','tracknumber':'2/10'},'duration':100}
    assert edition_artwork.release_slot(ref,RID,meta)=='1:2'
    meta['tags']['tracknumber']='3/10'
    assert edition_artwork.release_slot(ref,RID,meta) is None


def test_report_requires_current_manifest_csrf_and_idempotently_starts_real_queue(report):
    cfg,client,headers,tid,sha,path,base=report
    url=base.removesuffix('audio-check')+'evidence'
    assert client.get(url).json()['state']=='idle'
    assert client.post(url,json={}).status_code!=202
    allow_folder_check(cfg)
    started=client.post(url,headers=headers)
    assert started.status_code==202,started.text
    job=started.json()['job_id']
    assert client.post(url,headers=headers).json()['job_id']==job
    frozen=db.fetchone(cfg.db_path,'SELECT kind,payload FROM jobs WHERE id=?',(job,))
    item,=json.loads(frozen['payload'])['items']
    assert frozen['kind']==evidence.KIND and item['sha256']==sha
    assert client.get(url).json()['total']==1 and media.sha256_file(path)==sha
    assert client.get(url+'/covers').status_code==409
    drain(cfg)
    checked=client.get(url+'?group=cover').json()
    assert checked['state']=='succeeded' and checked['completed']==1 and checked['failed']==0
    expected_counts = {'cover': {'edition_unconfirmed': 1}, 'timing': {'asr_unavailable': 1}}
    assert checked['counts'] == expected_counts
    timed, = client.get(url+'?group=timing').json()['items']
    assert timed['track_id'] == tid and timed['outcome'] == 'asr_unavailable'
    assert client.get(url+'?group=timing&offset=1').json()['items'] == []
    assert client.get(url+'/covers').json()=={'tokens':{}}
    assert media.sha256_file(path)==sha
    assert client.post(url+'/retry?expected_round=0',headers=headers).status_code==409
    with db.transaction(cfg.db_path) as conn:
        conn.execute("""UPDATE job_items SET result=json_set(result,'$.outcome','source_unavailable',
                     '$.code','provider_cooldown') WHERE job_id=? AND item_key=?""", (job,tid))
    assert client.get(url).json()['retryable']==1
    assert client.post(url+'/retry?expected_round=0',headers=headers).status_code==202
    assert client.post(url+'/retry?expected_round=0',headers=headers).json()['round']==1
    assert client.get(url).json()['completed']==0
    drain(cfg)
    assert client.get(url).json()['counts'] == expected_counts
    assert client.get(url).json()['completed']==1 and media.sha256_file(path)==sha


def test_renewal_requires_an_existing_reference_and_original_permission():
    usage={'provider':'lrclib','allow_derived_analysis':True,'allow_cache':True,'cache_ttl':60}
    c={'provider':'lrclib','id':'lrclib:123','usage':usage,'transient_only':True,
       'match':{'state':'matching_metadata'},'instrumental_claim':False}
    a={'asr':{'words':[{}]},'alignment_usage':[{}],'candidates':[c]}
    assert evidence.expired_timing(a)==[123]
    assert not evidence.expired_timing({**a,'asr':{}})
    assert not evidence.expired_timing({**a,'alignment_usage':[]})
    assert not evidence.expired_timing({**a,'candidates':[{**c,'usage':{**usage,'allow_cache':False}}]})
    assert not evidence.expired_timing({**a,'candidates':[{**c,'instrumental_claim':True}]})


@pytest.mark.parametrize('vocal_credit', [False, True])
def test_instrumental_checked_beside_missing_cover_but_only_explicit_performance_counts(request, monkeypatch, vocal_credit):
    from mutagen.flac import FLAC
    from test_recognition_audit import generated

    def tagged_recording(cfg):
        # The standard two-second fixture is too short for a trusted embedded recording ID.
        path = generated(cfg)
        tag = FLAC(path)
        tag['artist'] = ['Artist']
        tag['musicbrainz_trackid'] = [RID]
        tag.save()
        return path

    monkeypatch.setattr('test_confirmed_fields.synthetic', tagged_recording)
    cfg, client, headers, tid, sha, path, base = request.getfixturevalue('report')
    url = base.removesuffix('audio-check') + 'evidence'
    allow_folder_check(cfg)
    with db.transaction(cfg.db_path) as conn:
        grant(conn, 'musicbrainz', 'metadata')
        meta = json.loads(conn.execute('SELECT metadata FROM tracks WHERE id=?', (tid,)).fetchone()[0])
        assert evidence.embedded_recording_id(meta) == RID
        analysis = json.loads(conn.execute('SELECT payload FROM analyses WHERE track_id=?', (tid,)).fetchone()[0])
        claim, = analysis['candidates']
        claim.update(lrc='', plain_lyrics='', instrumental_claim=True)
        conn.execute('UPDATE analyses SET payload=? WHERE track_id=?', (db.encode(analysis), tid))

    calls = []
    async def recording(self, provider, address, params):
        assert provider == 'musicbrainz' and address.endswith('/recording/' + RID)
        calls.append(address)
        works = [{'type': 'performance', 'target-type': 'work', 'work': {'id': ED}, 'attributes': ['instrumental']}]
        if vocal_credit:
            works.append({'type': 'vocal', 'target-type': 'artist'})
        return {'id': RID, 'artist-credit': [{'name': 'Artist'}], 'title': 'Original',
                'length': round(meta['duration'] * 1000), 'relations': works}
    monkeypatch.setattr(evidence.Providers, 'get', recording)
    assert client.post(url, headers=headers).status_code == 202
    drain(replace(cfg, external_metadata=True))
    page = client.get(url + '?group=instrumental').json()
    expected = 'vocal_credit' if vocal_credit else 'instrumental_confirmed'
    assert page['state'] == 'succeeded' and page['completed'] == page['total'] == 1
    assert page['counts'] == {'cover': {'edition_unconfirmed': 1}, 'instrumental': {expected: 1}}
    row, = page['items']
    assert row['track_id'] == tid and row['outcome'] == expected and len(calls) == 1
    saved = json.loads(db.fetchone(cfg.db_path, 'SELECT metadata FROM tracks WHERE id=?', (tid,))['metadata'])
    assert enrichment_gaps.verified_instrumental(saved) == (not vocal_credit)
    assert not saved.get('has_art') and not saved.get('lrc') and media.sha256_file(path) == sha
    assert client.get(url + '/covers').json() == {'tokens': {}}


def test_retry_secondary_group_preserves_conclusive_sibling_and_is_bound_to_input_sha(report):
    cfg, client, headers, tid, sha, path, base = report
    url = base.removesuffix('audio-check') + 'evidence'
    allow_folder_check(cfg)
    identity = client.post(url, headers=headers).json()['job_id']
    drain(cfg)
    original = {'group': 'cover', 'outcome': 'no_front', 'revision': sha}
    cutoff = {'group': 'timing', 'outcome': 'source_unavailable', 'code': 'rate_limited', 'revision': sha}
    result = {**original, 'additional': [cutoff]}
    with db.transaction(cfg.db_path) as conn:
        conn.execute('UPDATE job_items SET result=? WHERE job_id=? AND item_key=?', (db.encode(result), identity, tid))
    pending = client.get(url).json()
    assert pending['retryable'] == 1 and pending['counts']['timing'] == {'source_unavailable': 1}
    assert client.post(url + '/retry?expected_round=0', headers=headers).status_code == 202
    drain(cfg)
    finished = client.get(url).json()
    assert finished['retryable'] == 0 and finished['completed'] == finished['total'] == 1
    assert finished['counts'] == {'cover': {'no_front': 1}, 'timing': {'asr_unavailable': 1}}
    with db.transaction(cfg.db_path) as conn:
        conn.execute('UPDATE job_items SET result=? WHERE job_id=? AND item_key=?', (db.encode(result), identity, tid))
        conn.execute('UPDATE tracks SET sha256=? WHERE id=?', ('9' * 64, tid))
    assert client.get(url).json()['retryable'] == 0
    assert client.post(url + '/retry?expected_round=1', headers=headers).status_code == 409
    assert media.sha256_file(path) == sha


@pytest.mark.parametrize('cover_case', ['unknown-edition', 'invalid-cover', 'decoder-busy'])
def test_partial_timing_diagnostics_survive_missing_art_and_album_without_writing_lyrics(report, monkeypatch, cover_case):
    cfg, client, headers, tid, sha, path, base = report
    url = base.removesuffix('audio-check') + 'evidence'
    allow_folder_check(cfg)
    fetch_cover = cover_case != 'unknown-edition'
    if fetch_cover:
        monkeypatch.setattr(edition_artwork, 'edition_id', lambda *args: ED)
        async def invalid_image(self, provider, address, params=None, *, binary=False, headers=None):
            assert provider == 'coverartarchive'
            if binary:
                return base64.b64encode(b'broken image body').decode('ascii')
            return {'images':[{'front':True,'approved':True,'image':'https://example.test/invalid.jpg'}]}
        monkeypatch.setattr(evidence.Providers, 'get', invalid_image)
    job = str(uuid.uuid4())
    stamp = db.utcnow()
    with db.transaction(cfg.db_path) as conn:
        analysis = json.loads(conn.execute('SELECT payload FROM analyses WHERE track_id=?', (tid,)).fetchone()[0])
        analysis['candidates'][0]['lrc'] = '[00:00.10]Тихая река\n[00:01.20]Синие волны'
        analysis['asr'] = {'input_sha256': sha, 'remote_job_id': 'words-fixture', 'engine': 'gigaam',
                           'language': 'ru', 'word_probabilities': False, 'words': [
                               {'word':'тихая', 'start':.1, 'end':.3}, {'word':'река', 'start':.3, 'end':.6}]}
        conn.execute('UPDATE analyses SET payload=? WHERE track_id=?', (db.encode(analysis), tid))
        conn.execute("""INSERT INTO jobs(id,kind,state,stage,payload,total,created_at,updated_at)
                        VALUES(?,'transcribe','succeeded','completed',?,1,?,?)""",
                     (job, db.encode({'items':[{'track_id':tid,'sha256':sha}]}), stamp, stamp))
        conn.execute('INSERT INTO job_items VALUES(?,?,?,?)',
                     (job, tid, 'succeeded', db.encode({'inference_job_id':'words-fixture'})))
    started = client.post(url, headers=headers)
    assert started.status_code == 202
    worker_cfg = replace(cfg, external_metadata=fetch_cover)
    if cover_case == 'decoder-busy':
        from phonoteka import artwork
        ident = started.json()['job_id']
        with monkeypatch.context() as blocked:
            blocked.setattr(artwork, 'acquire_slot', lambda: False)
            drain(worker_cfg)
        paused = client.get(url).json()
        assert paused['state'] == 'queued' and paused['retry_at']
        item = db.fetchone(cfg.db_path,'SELECT state,result FROM job_items WHERE job_id=? AND item_key=?',(ident,tid))
        checkpoint = json.loads(item['result'])
        assert item['state'] == 'deferred' and checkpoint['additional'][0]['timing']['anchored'] == 1
        # Make the decoder retry due without sleeping. A successful sibling must not run again.
        with db.transaction(cfg.db_path) as conn:
            conn.execute("UPDATE jobs SET payload=json_set(payload,'$.retry_at',0) WHERE id=?", (ident,))
        def no_second_comparison(*args, **kwargs):
            pytest.fail('timing comparison repeated while retrying the image decoder')
        monkeypatch.setattr(evidence.audio_check, 'compare', no_second_comparison)
    drain(worker_cfg)
    page = client.get(url + '?group=timing').json()
    cover_outcome = 'invalid_cover' if fetch_cover else 'edition_unconfirmed'
    assert page['state'] == 'succeeded' and page['completed'] == 1 and page['failed'] == 0
    assert page['counts'] == {'cover': {cover_outcome: 1}, 'timing': {'partial': 1}}
    row, = page['items']
    assert row['timing']['anchored'] == 1 and row['timing']['lines'] == 2
    assert [line['line'] for line in row['timing']['line_details']] == [1,2]
    assert not client.get('/api/tracks/' + tid).json().get('lrc')
    assert media.sha256_file(path) == sha and client.get(url + '/covers').json() == {'tokens': {}}


def test_resume_after_worker_restart_preserves_retry_code_and_completed_sibling(report):
    from phonoteka.worker import Worker
    cfg, client, headers, tid, sha, path, base = report
    url = base.removesuffix('audio-check') + 'evidence'
    allow_folder_check(cfg)
    identity = client.post(url, headers=headers).json()['job_id']
    previous = {'group':'cover','outcome':'source_unavailable','code':'rate_limited',
                'revision':sha,'additional':[{'group':'timing','outcome':'reference_unavailable','revision':sha}]}
    with db.transaction(cfg.db_path) as conn:
        conn.execute("UPDATE jobs SET state='running' WHERE id=?", (identity,))
        conn.execute("INSERT INTO job_items VALUES(?,?, 'running',?)", (identity,tid,db.encode(previous)))
    Worker(cfg).recover_jobs()
    checkpoint = db.fetchone(cfg.db_path, 'SELECT state,result FROM job_items WHERE job_id=? AND item_key=?', (identity,tid))
    assert checkpoint['state'] == 'deferred' and json.loads(checkpoint['result'])['code'] == 'rate_limited'
    resumed = client.post('/api/jobs/'+identity+'/resume', headers=headers)
    assert resumed.status_code == 200, resumed.text
    drain(cfg)
    page = client.get(url).json()
    assert page['state'] == 'succeeded' and page['total'] == page['completed'] == 1
    assert page['counts'] == {'cover':{'edition_unconfirmed':1}, 'timing':{'reference_unavailable':1}}
    assert page['retryable'] == 0 and media.sha256_file(path) == sha


def test_v2_report_backfills_omitted_groups_and_files_from_original_scan_only(report):
    cfg, client, headers, tid, sha, path, base = report
    url = base.removesuffix('audio-check') + 'evidence'
    allow_folder_check(cfg)
    identity = client.post(url, headers=headers).json()['job_id']
    drain(cfg)
    other, changed, unscanned = (str(uuid.uuid4()) for _ in range(3))
    with db.transaction(cfg.db_path) as conn:
        run = preparation.load(conn)
        scan_page = 'fill_page:' + run['scan_id'] + ':0'
        meta = json.loads(conn.execute('SELECT metadata FROM tracks WHERE id=?', (tid,)).fetchone()[0])
        # Version 2 omitted songs with an existing cover but no album or synced lyrics.
        meta['has_art'] = True
        stamp = db.utcnow()
        for index, song in enumerate((other, changed, unscanned)):
            revision = '9' * 64 if song == changed else sha
            conn.execute('INSERT INTO tracks(id,relative_path,sha256,metadata,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                         (song, f'additional-{index}.flac', revision, db.encode({**meta, 'sha256': revision}), stamp, stamp))
            conn.execute("""INSERT INTO analyses(track_id,input_sha256,payload,updated_at)
                            SELECT ?,?,payload,updated_at FROM analyses WHERE track_id=?""", (song, revision, tid))
        conn.execute('UPDATE settings SET value=? WHERE key=?', (db.encode([[tid,sha], [other,sha], [changed,sha]]), scan_page))
        conn.execute("UPDATE jobs SET payload=json_set(payload,'$.evidence_version',2) WHERE id=?", (identity,))
        conn.execute('UPDATE job_items SET result=? WHERE job_id=? AND item_key=?',
                     (db.encode({'group':'cover','outcome':'no_front','revision':sha}), identity, tid))
    # Old conclusive cover remains readable while suggestions omitted in v2 are offered.
    previous = client.get(url + '?group=cover').json()
    assert previous['counts'] == {'cover': {'no_front': 1}} and previous['items'][0]['track_id'] == tid
    assert previous['retryable'] == 2
    first = client.post(url + '/retry?expected_round=0', headers=headers)
    assert first.status_code == 202, first.text
    assert client.post(url + '/retry?expected_round=0', headers=headers).json() == first.json()
    drain(cfg)
    result = client.get(url + '?group=timing').json()
    assert result['state'] == 'succeeded' and result['completed'] == result['total'] == 2
    assert result['counts'] == {'cover': {'no_front': 1}, 'timing': {'asr_unavailable': 2}}
    assert [song['track_id'] for song in result['items']] == [other, tid]
    assert [song['track_id'] for song in client.get(url + '?group=timing&offset=1').json()['items']] == [tid]
    assert result['retryable'] == 0 and media.sha256_file(path) == sha


def _expired_reference_with_words(conn, tid, sha):
    analysis = json.loads(conn.execute('SELECT payload FROM analyses WHERE track_id=?', (tid,)).fetchone()[0])
    # Reproduce normal content expiry. No prior alignment or cached words from LRCLIB remain.
    analysis['candidates'][0]['usage']['acquired_at'] = 1
    analysis = evidence.provider_policy.prepare_analysis(conn, analysis, register=False)
    candidate, = analysis['candidates']
    assert candidate['transient_only'] and 'lrc' not in candidate
    analysis['asr'] = {'input_sha256': sha, 'remote_job_id': 'independent-words', 'engine': 'gigaam',
                       'language': 'ru', 'word_probabilities': False, 'words': [
                           {'word': 'тихая', 'start': .1, 'end': .3}, {'word': 'река', 'start': .3, 'end': .6}]}
    return analysis


def _save_word_receipt(conn, tid, sha):
    job, stamp = str(uuid.uuid4()), db.utcnow()
    conn.execute("""INSERT INTO jobs(id,kind,state,stage,payload,total,created_at,updated_at)
                    VALUES(?,'transcribe','succeeded','completed',?,1,?,?)""",
                 (job, db.encode({'items': [{'track_id': tid, 'sha256': sha}]}), stamp, stamp))
    conn.execute('INSERT INTO job_items VALUES(?,?,?,?)',
                 (job, tid, 'succeeded', db.encode({'inference_job_id': 'independent-words'})))


@pytest.mark.parametrize('prior', ['cover', 'skipped'])
def test_v3_retry_checks_only_omitted_timing_with_bound_words_and_original_permission(report, monkeypatch, prior):
    cfg, client, headers, tid, sha, path, base = report
    url = base.removesuffix('audio-check') + 'evidence'
    allow_folder_check(cfg)
    identity = client.post(url, headers=headers).json()['job_id']
    drain(cfg)
    original = {'group': prior, 'outcome': 'no_front' if prior == 'cover' else 'no_evidence', 'revision': sha}
    with db.transaction(cfg.db_path) as conn:
        if prior == 'skipped':
            conn.execute("""UPDATE tracks SET metadata=json_set(metadata,'$.has_art',1,'$.tags.album','Collection')
                            WHERE id=?""", (tid,))
        conn.execute("UPDATE jobs SET payload=json_set(payload,'$.evidence_version',3) WHERE id=?", (identity,))
        conn.execute('UPDATE job_items SET result=? WHERE job_id=? AND item_key=?',
                     (db.encode(original), identity, tid))
        analysis = _expired_reference_with_words(conn, tid, sha)
        conn.execute('UPDATE analyses SET payload=? WHERE track_id=?', (db.encode(analysis), tid))
    # A transcript alone does not prove which audio the worker transcribed.
    assert client.get(url).json()['retryable'] == 0
    with db.transaction(cfg.db_path) as conn:
        _save_word_receipt(conn, tid, sha)
        conn.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',
                     ('track_field_policy:' + tid, db.encode({'version': 1, 'locks': {'lrc': {}}})))
    assert client.get(url).json()['retryable'] == 0
    with db.transaction(cfg.db_path) as conn:
        conn.execute('UPDATE settings SET value=? WHERE key=?',
                     (db.encode({'version': 2, 'locks': {}}), 'track_field_policy:' + tid))
        conn.execute("""UPDATE analyses SET payload=json_set(payload,'$.candidates[0].usage.candidate_id',
                        'lrclib:999') WHERE track_id=?""", (tid,))
    assert client.post(url + '/retry?expected_round=0', headers=headers).status_code == 409
    with db.transaction(cfg.db_path) as conn:
        conn.execute('UPDATE analyses SET payload=? WHERE track_id=?', (db.encode(analysis), tid))
    calls = []

    async def fresh(self, provider, address, params=None):
        calls.append((provider, address))
        return {'id': 123, 'trackName': 'Original', 'artistName': 'Artist', 'duration': 2,
                'instrumental': False, 'syncedLyrics': '[00:00.10]Тихая река\n[00:01.20]Синие волны'}

    monkeypatch.setattr(evidence.Providers, 'get', fresh)
    assert client.get(url).json()['retryable'] == 1
    first = client.post(url + '/retry?expected_round=0', headers=headers)
    assert first.status_code == 202 and first.json()['job_id'] == identity
    assert client.post(url + '/retry?expected_round=0', headers=headers).json() == first.json()
    drain(replace(cfg, external_metadata=True))
    page = client.get(url + '?group=timing').json()
    assert page['state'] == 'succeeded' and page['completed'] == page['total'] == 1
    expected = {'timing': {'partial': 1}}
    if prior == 'cover':
        expected['cover'] = {'no_front': 1}
    assert page['counts'] == expected
    assert page['items'][0]['timing']['anchored'] == 1
    assert page['retryable'] == 0 and client.post(url + '/retry?expected_round=1', headers=headers).status_code == 409
    assert calls == [('lrclib', 'https://lrclib.net/api/get/123')]
    assert media.sha256_file(path) == sha and not client.get('/api/tracks/' + tid).json().get('lrc')


@pytest.mark.parametrize('change', ['before', 'during'])
def test_transcript_retry_cannot_switch_reference_or_classify_an_instrumental(report, monkeypatch, change):
    cfg, client, headers, tid, sha, path, base = report
    url = base.removesuffix('audio-check') + 'evidence'
    allow_folder_check(cfg)
    identity = client.post(url, headers=headers).json()['job_id']
    drain(cfg)
    with db.transaction(cfg.db_path) as conn:
        conn.execute("UPDATE jobs SET payload=json_set(payload,'$.evidence_version',3) WHERE id=?", (identity,))
        original = {'group': 'cover', 'outcome': 'no_front', 'revision': sha}
        conn.execute('UPDATE job_items SET result=? WHERE job_id=? AND item_key=?',
                     (db.encode(original), identity, tid))
        analysis = _expired_reference_with_words(conn, tid, sha)
        conn.execute('UPDATE analyses SET payload=? WHERE track_id=?', (db.encode(analysis), tid))
        _save_word_receipt(conn, tid, sha)
    assert client.post(url + '/retry?expected_round=0', headers=headers).status_code == 202

    def replace_candidate():
        candidate = analysis['candidates'][0]
        candidate['id'] = candidate['usage']['candidate_id'] = 'lrclib:456'
        candidate['instrumental_claim'] = change == 'before'
        with db.transaction(cfg.db_path) as conn:
            conn.execute('UPDATE analyses SET payload=? WHERE track_id=?', (db.encode(analysis), tid))

    calls = []
    if change == 'before':
        replace_candidate()

    async def fetch(self, provider, address, params=None):
        calls.append(address)
        replace_candidate()
        return {'id': 123, 'trackName': 'Original', 'artistName': 'Artist', 'duration': 2,
                'instrumental': False, 'syncedLyrics': '[00:00.10]Тихая река\n[00:01.20]Синие волны'}

    monkeypatch.setattr(evidence.Providers, 'get', fetch)
    drain(replace(cfg, external_metadata=True))
    page = client.get(url + '?group=timing').json()
    assert page['counts'] == {'cover': {'no_front': 1}, 'timing': {'evidence_changed': 1}}
    assert calls == ([] if change == 'before' else ['https://lrclib.net/api/get/123'])
    assert media.sha256_file(path) == sha


def test_v3_retry_adds_missing_album_item_only_if_bound_to_original_scan(report):
    cfg, client, headers, tid, sha, path, base = report
    url = base.removesuffix('audio-check') + 'evidence'
    allow_folder_check(cfg)
    identity = client.post(url, headers=headers).json()['job_id']
    drain(cfg)
    omitted = str(uuid.uuid4())
    with db.transaction(cfg.db_path) as conn:
        conn.execute("UPDATE jobs SET payload=json_set(payload,'$.evidence_version',3) WHERE id=?", (identity,))
        scan_page = 'fill_page:' + preparation.load(conn)['scan_id'] + ':0'
        meta = json.loads(conn.execute('SELECT metadata FROM tracks WHERE id=?', (tid,)).fetchone()[0])
        meta['has_art'] = True
        assert set(enrichment_gaps.missing_fields(meta)) == {'album', 'synced_lyrics'}
        stamp = db.utcnow()
        conn.execute('INSERT INTO tracks(id,relative_path,sha256,metadata,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                     (omitted, 'omitted.flac', sha, db.encode(meta), stamp, stamp))
        analysis = _expired_reference_with_words(conn, tid, sha)
        conn.execute('INSERT INTO analyses(track_id,input_sha256,payload,updated_at) VALUES(?,?,?,?)',
                     (omitted, sha, db.encode(analysis), stamp))
        _save_word_receipt(conn, omitted, sha)
    assert client.get(url).json()['retryable'] == 0
    with db.transaction(cfg.db_path) as conn:
        conn.execute('UPDATE settings SET value=? WHERE key=?', (db.encode([[tid, sha], [omitted, sha]]), scan_page))
    assert client.get(url).json()['retryable'] == 1
    assert client.post(url + '/retry?expected_round=0', headers=headers).status_code == 202
    frozen = json.loads(db.fetchone(cfg.db_path, 'SELECT payload FROM jobs WHERE id=?', (identity,))['payload'])
    assert [item['track_id'] for item in frozen['items']] == [tid, omitted]
    assert client.get(url).json()['completed'] == 1 and media.sha256_file(path) == sha


def test_redacted_fingerprint_can_neither_identify_nor_contradict_on_missing_tags(monkeypatch):
    monkeypatch.setattr(evidence.fields,'recording',lambda *args:([],[],'recording_unconfirmed'))
    meta={'duration':120,'tags':{'title':'Song','artist':'Artist','musicbrainz_trackid':ED}}
    c={'identification':'audio_fingerprint','provider':'acoustid','recording_id':ED,
       'match':{'state':'fingerprint_match'},'transient_only':True}
    assert evidence.bound_recording(None,meta,{'candidates':[c]})==ED
    assert evidence.bound_recording(None,{'duration':120,'tags':{'title':'Song','artist':'Artist'}},{'candidates':[c]}) is None
    assert evidence.bound_recording(None,meta,{'candidates':[{**c,'recording_id':'9eb20c16-5678-4770-988b-9f70e69dba13'}]}) is None
    assert evidence.bound_recording(None,meta,{'candidates':[{**c,'tags':{'artist':'Different','title':'Song'}}]}) is None
