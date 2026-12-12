"""Explicit, revision-bound follow-up for an existing folder report."""
import json
import re
import time
import uuid

from fastapi import Query, Request
from pydantic import BaseModel, ConfigDict, Field

from . import (audio_check, automatic_quality, catalog_recovery, catalog_sources,
               collection_evidence as ev, confirmed_fields as fields, db, enrichment_gaps,
               field_policy, media, preparation, provider_attempts, provider_policy, security, webhooks)
from .providers import (Providers, ProviderError, authorization, embedded_recording_id,
                        matching_timed_lyrics, normalized, scalar)


class Selection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    round: int = Field(ge=0, strict=True)
    token: str = Field(pattern='^[0-9a-f]{64}$')
    exclude_artist: str = Field(default='', max_length=256)


def excluded_artist(meta, name):
    if not name:
        return False
    tags = meta.get('tags') or {}
    return any(name in normalized(str(tags.get(key) or '')) for key in ('artist', 'albumartist'))


def usable(conn, provider, kind):
    rule = provider_policy.rule(conn, provider, kind)
    return (all(rule.get('allow_' + op) for op in ('fetch', 'cache', 'derived_analysis'))
            and rule.get('cache_ttl', 0) > 0)


def stored_isrc(conn, analysis):
    # A retained identifier is only a lookup key. A single sample cannot
    # promote an ISRC result into an approved recording.
    matches = [c for c in analysis.get('candidates', []) if c.get('provider') == 'shazam'
               and c.get('identification') == 'audio_fingerprint'
               and (c.get('match') or {}).get('state') == 'fingerprint_match']
    codes = {c.get('isrc') for c in matches}
    if len(codes) != 1 or len({c.get('provider_recording_id') for c in matches}) != 1:
        return None
    code = next(iter(codes))
    if (not isinstance(code, str) or not re.fullmatch('[A-Z]{2}[A-Z0-9]{3}[0-9]{7}', code)
            or not all(fields.permitted(conn, c, ('derived_analysis',)) for c in matches)):
        return None
    return code


def album_key(conn, row, meta, analysis):
    ref = ev.bound_recording(conn, meta, analysis)
    embedded = embedded_recording_id(meta)
    if embedded and ref != embedded:
        return None
    code = stored_isrc(conn, analysis)
    if not ref and not code:
        return None
    return {'id': ref, 'isrc': code}


def select(conn, row, meta, analysis, previous, excluded):
    tags = meta.get('tags') or {}
    if (ev.excluded(row, meta, analysis) or excluded_artist(meta, excluded)
            or not analysis or not meta.get('write_supported')
            or any(not normalized(scalar(tags, k)) or len(scalar(tags, k)) > 512
                   or isinstance(tags.get(k), list) and len(tags[k]) != 1 for k in ('title', 'artist'))
            or not fields.number(meta.get('duration')) or not 3 <= meta['duration'] <= 3600):
        return {}
    audit = meta.get('audit') or {}
    if (audit.get('state') != 'passed' or audit.get('sha256') != row['sha256']
            or audit.get('profile') != 'full_decode_all_audio_streams'
            or not fields.HASH.fullmatch(str(audit.get('audio_identity', '')))):
        return {}
    locks = field_policy.load(conn, row['id'])['locks']
    missing = set(enrichment_gaps.missing_fields(meta))
    selected = {}
    if ((('cover' in missing and 'cover' not in locks) or ('cover' not in missing and 'album' in missing))
            and ('album' not in missing or 'album' not in locks)
            and previous.get('cover', {}).get('outcome') not in ('front_found', 'cover_conflict', 'no_front')
            and usable(conn, 'musicbrainz', 'metadata') and usable(conn, 'coverartarchive', 'cover')):
        key = album_key(conn, row, meta, analysis)
        if key:
            selected['cover'] = key
    if ('synced_lyrics' in missing and 'instrumental' not in previous and not ev.instrumental_claims(analysis)
            and previous.get('timing', {}).get('outcome') not in ('consistent', 'constant_offset', 'timing_disagreement')
            and usable(conn, 'lrclib', 'lyrics')):
        texts = audio_check.candidates(conn, row, analysis, set())
        if texts is not None:
            selected['timing'] = 'cached' if texts else 'refresh'
    return selected


def context(conn, settings, run_id, active):
    from .worker import root_identity
    run = preparation.load(conn)
    job = conn.execute('SELECT * FROM jobs WHERE id=? AND kind=? AND auth_epoch=?',
                       (ev.review_id(run_id), ev.KIND, active['auth_epoch'])).fetchone()
    if (not job or run.get('id') != str(run_id) or run.get('state') != 'review' or not run.get('autofill')
            or run.get('epoch') != active['auth_epoch'] or run.get('root') != root_identity(settings.work_root)):
        raise security.error(409, 'preparation_stale', 'Обновите отчёт папки.')
    payload = json.loads(job['payload'])
    if payload.get('run_id') != str(run_id) or payload['root'] != run['root']:
        raise security.error(409, 'preparation_stale', 'Изменилась проверяемая папка.')
    return job, payload


def binding(row, saved, groups):
    return fields.digest([row['id'], row['sha256'], row['metadata'], saved['updated_at'], saved['payload'], groups])


def limited_retry(part):
    # The first version collapsed full pages and transport errors to one
    # outcome. A previous stronger comparison could also hide its error code.
    return (part.get('recovery_checked') is True and not part.get('limited_checked')
            and (part.get('outcome') == 'source_unavailable' and part.get('code') == 'incomplete_search'
                 or part.get('recovery_code') == 'source_unavailable'))


def plan(conn, settings, job, payload, artist):
    if (job['state'] not in ('succeeded', 'completed_with_errors') or job['cancel_requested']
            or payload.get('pause_requested') or not settings.external_metadata):
        raise security.error(409, 'preparation_unavailable', 'Проверьте состояние очереди и доступ к каталогам.')
    exclude = normalized(artist.strip())
    if artist.strip() and not exclude:
        raise security.error(422, 'invalid_artist', 'Укажите имя исполнителя.')
    prior = payload.get('recovery')
    if prior:
        if exclude and exclude != prior['exclude']:
            raise security.error(409, 'preparation_stale', 'Повтор сохраняет исходное исключение исполнителя.')
        exclude = prior['exclude']
    ignored = fields.active_tracks(conn) | set(catalog_sources.completed_sources(conn))
    frozen = {i['track_id']: i for i in payload['items']}
    choices = {}
    if not prior or not prior.get('limited_pass'):
        rows = conn.execute("""SELECT t.*,a.payload,a.updated_at as analysis_time,i.result FROM job_items i
            JOIN tracks t ON t.id=i.item_key AND t.is_current=1 AND t.sha256=json_extract(i.result,'$.revision')
            JOIN analyses a ON a.track_id=t.id AND a.input_sha256=t.sha256
            WHERE i.job_id=? AND i.state='succeeded' ORDER BY t.id""", (job['id'],))
        for row in rows:
            key = row['id']
            if key in ignored or frozen.get(key, {}).get('sha256') != row['sha256']:
                continue
            previous = {v['group']: v for v in ev.receipts(json.loads(row['result']))}
            if prior and ('timing' not in frozen[key].get('recovery', {}).get('groups', [])
                          or previous.get('timing', {}).get('revision') != row['sha256']
                          or not limited_retry(previous.get('timing', {}))):
                continue
            groups = select(conn, row, json.loads(row['metadata']), json.loads(row['payload']), previous, exclude)
            if prior:
                groups = {k:v for k,v in groups.items() if k == 'timing'}
            if groups:
                try:
                    provider_policy.require_track(settings, row, 'derived_analysis', conn=conn)
                except media.MediaError:
                    continue
                saved = {'updated_at': row['analysis_time'], 'payload': row['payload']}
                choices[key] = {'groups': sorted(groups), 'binding': binding(row, saved, groups)}
                if prior:
                    choices[key]['limited_pass'] = True
    current = payload.get('review_round', 0)
    return {'tracks': len(choices), 'albums': sum('cover' in v['groups'] for v in choices.values()),
            'timings': sum('timing' in v['groups'] for v in choices.values()), 'round': current,
            'token': fields.digest([job['id'], current, exclude, choices])}, choices


def submit(conn, settings, job, payload, selection):
    if payload.get('recovery', {}).get('token') == selection.token and payload.get('review_round') == selection.round + 1:
        return {'job_id': job['id'], 'round': selection.round + 1}
    info, choices = plan(conn, settings, job, payload, selection.exclude_artist)
    if (not choices or info['token'] != selection.token or info['round'] != selection.round
            or not webhooks.can_accept(conn)):
        raise security.error(409, 'preparation_stale', 'Изменился состав записей. Повторите поиск.')
    for item in payload['items']:
        key = item['track_id']
        if key in choices:
            item['recovery'] = choices[key]
            conn.execute("UPDATE job_items SET state='deferred' WHERE job_id=? AND item_key=?", (job['id'], key))
    prior = payload.get('recovery')
    payload.update(recovery={'token': selection.token, 'limited_pass':bool(prior),
                             'exclude': prior['exclude'] if prior else normalized(selection.exclude_artist.strip())},
                   review_round=selection.round+1, evidence_deadline=time.time()+3600)
    payload.pop('retry_at', None)
    conn.execute("""UPDATE jobs SET state='queued',stage='pending',completed=completed-?,updated_at=?,
                    payload=?,error=NULL WHERE id=?""", (len(choices), db.utcnow(), db.encode(payload), job['id']))
    db.event(conn, 'job_resumed', {'job_id':job['id'], 'kind':ev.KIND, 'count':len(choices), 'round':selection.round+1})
    return {'job_id':job['id'], 'round':selection.round+1}



def previous_parts(conn, job, item):
    hit = conn.execute('SELECT result FROM job_items WHERE job_id=? AND item_key=?', (job['id'],item['track_id'])).fetchone()
    values = ev.receipts(json.loads(hit['result'])) if hit and hit['result'] else []
    for part in values:
        part.pop('retry_at', None)
    return {v['group']: v for v in values if v.get('revision') == item['sha256'] and v['group'] != 'skipped'}


def inspect(conn, settings, job, item):
    row, meta, analysis, saved = ev.read_input(conn, item)
    previous = previous_parts(conn, job, item)
    chosen = item['recovery']
    ignored = json.loads(job['payload'])['recovery']['exclude']
    marker = 'limited_checked' if chosen.get('limited_pass') else 'recovery_checked'
    pending = [k for k in chosen['groups'] if not previous.get(k,{}).get(marker)]
    if not pending:
        return previous, None
    if (not saved or row['id'] in catalog_sources.completed_sources(conn)
            or row['id'] in fields.active_tracks(conn, job['id'])):
        return previous, None
    current = select(conn, row, meta, analysis, previous, ignored)
    if chosen.get('limited_pass'):
        current = {k:v for k,v in current.items() if k == 'timing'}
    if sorted(current) != chosen['groups'] or binding(row, saved, current) != chosen['binding']:
        return previous, None
    try:
        provider_policy.require_track(settings, row, 'derived_analysis', conn=conn)
    except media.MediaError:
        return previous, None
    return previous, (row, meta, analysis, {k:current[k] for k in pending})


def start_snapshot(settings, job, item):
    with db.connect(settings.db_path) as conn:
        conn.execute('BEGIN')
        return inspect(conn, settings, job, item)


def timing_result(conn, row, meta, analysis, options):
    if not options:
        return {'outcome':'reference_missing'}, []
    incomplete = {c.get('search_incomplete') for c in options if c.get('search_incomplete')}
    if incomplete and incomplete != {'search_truncated'}:
        return {'outcome':'source_unavailable', 'code':'incomplete_search'}, []
    result, choices = compare_options(conn, row, meta, analysis, options)
    if incomplete:
        # A full search page supplies positive evidence only. Other versions
        # may exist, so never infer uniqueness or absence from these rows.
        if result['outcome'] == 'reference_conflict':
            return {**result, 'code':'search_truncated'}, []
        result.update(outcome='limited_reference' if choices else 'limited_search', code='search_truncated')
        choices = [{**c, 'search_incomplete':'search_truncated','timing_verified':False} for c in choices]
    return result, choices


def compare_options(conn, row, meta, analysis, options):
    exact = [c for c in options if (c.get('match') or {}).get('state') == 'matching_metadata']
    if not exact:
        invalid = any(set(c['match']['reasons']) & {'invalid_lyrics','lyrics_out_of_range'} for c in options)
        return {'outcome':'invalid_reference' if invalid else 'metadata_mismatch'}, []
    choices = [c for c in exact if matching_timed_lyrics(c)]
    if any(c.get('instrumental_claim') for c in exact):
        return {'outcome':'reference_conflict' if choices else 'instrumental_reference'}, []
    if not choices:
        return {'outcome':'no_synced_lyrics'}, []
    asr = analysis.get('asr') or {}
    texts = sorted({c['lrc'] for c in choices})
    russian = any(audio_check.language([text]) == 'ru' for text in texts)
    if (not automatic_quality.inference_bound(conn,row,asr)
            or russian and (asr.get('engine'),asr.get('language')) != ('gigaam','ru')):
        return {'outcome':'reference_found'}, choices
    best = audio_check.compare(texts, asr, meta['duration'], detailed=True)
    state = best.get('classification',best['state'])
    if len(texts) != 1:
        state = 'reference_conflict'
    return {'outcome':state, 'timing':best}, choices


async def lookup_release(providers, key, meta, authorize):
    identity = key['id']
    if not identity:
        code = key['isrc']
        authorize()
        page = await providers.get('musicbrainz', 'https://' + providers.settings.musicbrainz_host + '/ws/2/isrc/' + code,
                                   {'fmt':'json','inc':'artist-credits'})
        authorize()
        if (not isinstance(page, dict) or page.get('isrc') != code
                or not isinstance(page.get('recordings'),list) or len(page['recordings']) != 1
                or not isinstance(page['recordings'][0],dict)):
            return None
        identity = page['recordings'][0].get('id')
    return await catalog_recovery.discover(providers, identity, meta, authorize, isrc=key['isrc'])


def enrich(conn, analysis, fresh):
    by_id = {c['id']: c for c in fresh}
    old = analysis.get('candidates', [])
    kept = [c for c in old if c.get('id') not in by_id]
    if len(kept) + len(by_id) > 128:
        return 'candidate_limit'
    for candidate in old:
        key = candidate.get('id')
        if key not in by_id or candidate.get('transient_only'):
            continue
        new = by_id[key]
        for field in ('cover','lrc','tags'):
            if candidate.get(field) and candidate[field] != new.get(field):
                return 'cover_conflict' if field == 'cover' else 'reference_conflict'
    for c in by_id.values():
        c['usage'] = provider_policy.candidate_usage(conn,c)
        if not fields.permitted(conn,c,('cache','derived_analysis')):
            return 'source_restricted'
    for c in by_id.values():
        provider_policy.register_values(conn,c,c['usage'])
    analysis['candidates'] = [*kept,*by_id.values()]
    return None


def index_release(conn, row, meta, analysis, result):
    if not result:
        return 'edition_unconfirmed'
    candidates = [result['recording'],result['release'],*result['covers']]
    error = enrich(conn, analysis, candidates)
    if error:
        return error
    # Keep only references and hashes outside the expiring provider cache.
    analysis['catalog_recovery'] = {
        'revision':row['sha256'], 'recording_id':result['recording_id'], 'release_ids':result['release_ids'],
        'release':result['release']['id'], 'recording':result['recording']['id'],
        'covers':[c['id'] for c in result['covers']], 'digest':fields.digest(candidates),
    }
    if not embedded_recording_id(meta):
        return 'edition_candidate'
    if not verified(conn, row, meta, analysis):
        return 'cover_conflict'
    if result['covers']:
        return 'front_found'
    return 'no_front' if scalar(meta['tags'],'album').strip() else 'album_found'


def verified(conn, row, meta, analysis):
    proof = analysis.get('catalog_recovery') or {}
    ref = embedded_recording_id(meta)
    if (not ref or not isinstance(proof,dict) or not isinstance(proof.get('covers'),list)
            or not isinstance(proof.get('release_ids'),list) or not proof.get('release_ids')
            or not all(isinstance(v,str) for v in [proof.get('recording'),proof.get('release'),proof.get('digest'),
                                                      *proof['release_ids'],*proof['covers']])
            or proof.get('recording_id') != ref or proof.get('revision') != row['sha256']
            or ev.bound_recording(conn,meta,analysis) != ref):
        return None
    by_id = {c.get('id'):c for c in analysis.get('candidates', [])}
    candidates = [by_id.get(k) for k in [proof['recording'], proof['release'], *proof['covers']]]
    if (not all(candidates) or fields.digest(candidates) != proof['digest']
            or not all(fields.permitted(conn,c,('cache','embed','derived_analysis')) for c in candidates)):
        return None
    recording, release, *covers = candidates
    album = normalized(scalar(release.get('tags',{}),'album'))
    ids = set(proof['release_ids'])
    current = normalized(scalar(meta['tags'],'album'))
    if (not album or current and album != current or release.get('release_id') not in ids
            or any(normalized(scalar(recording.get('tags',{}),k)) != normalized(scalar(meta['tags'],k))
                   for k in ('title','artist'))
            or not fields.number(meta.get('duration')) or not fields.number(recording.get('duration'))
            or abs(meta['duration'] - recording['duration']) > 2
            or recording.get('recording_id') != ref or recording.get('match',{}).get('state') != 'matching_metadata'
            or {r['id'] for r in recording['releases']} != ids
            or any(r['status'] != 'Official' or normalized(r['title']) != album for r in recording['releases'])):
        return None
    if covers and ({c['release_id'] for c in covers} != ids or len({c['cover'] for c in covers}) != 1
                   or any(c.get('cover') and c['cover'] != covers[0]['cover'] and fields.permitted(conn,c)
                          for c in by_id.values())):
        return None
    return recording,release,covers


def choose_prior(previous, fresh):
    # Never erase a better comparison or relabel an incomplete line as approved.
    old = (previous or {}).get('timing') or {}
    detail = fresh.get('timing') or {}
    def rank(check):
        return (check.get('coverage',0), check.get('anchored',0), -(check.get('median_ms') or 0))
    if old and (not detail or rank(detail) < rank(old)):
        if fresh.get('outcome') in ('reference_conflict', 'limited_reference'):
            return {**fresh, 'timing':old}
        return {**previous,'recovery_code':fresh['outcome']}
    return fresh


def compare_references(settings, row, meta, analysis, options):
    with db.connect(settings.db_path) as conn:
        conn.execute('BEGIN')
        if options is None:
            options = [c for c in analysis.get('candidates',[]) if c.get('provider')=='lrclib'
                       and c.get('lrc') and 'instrumental_claim' in c
                       and fields.permitted(conn, c, ('cache','derived_analysis'))]
        return timing_result(conn, row, meta, analysis, options)


def commit(settings, job, item, responses, errors, authorize):
    authorize()
    with db.transaction(settings.db_path) as conn:
        previous, snapshot = inspect(conn, settings, job, item)
        parts = {k:dict(v) for k,v in previous.items()}
        if not snapshot:
            marker = 'limited_checked' if item['recovery'].get('limited_pass') else 'recovery_checked'
            for group in item['recovery']['groups']:
                if parts.get(group,{}).get(marker):
                    continue
                part = parts.setdefault(group, {'group':group,'outcome':'evidence_changed','revision':item['sha256']})
                part.update(recovery_code='evidence_changed',recovery_checked=True)
                if group == 'timing':
                    part['limited_checked'] = True
            return ev.pack_receipts(list(parts.values()))
        row,meta,analysis,pending = snapshot
        mutated = False
        for group in pending:
            if group in errors:
                result = errors[group]
            elif group == 'timing':
                result, candidates = responses[group]
                if candidates and pending[group] != 'cached':
                    error = enrich(conn,analysis,candidates)
                    if error:
                        result = {'outcome':error}
                    else:
                        result['reference_ids'] = [v['id'] for v in candidates]
                        mutated = True
            else:
                updated = dict(analysis)
                state = index_release(conn,row,meta,updated,responses[group])
                if state in ('album_found','front_found','no_front','edition_candidate'):
                    analysis = updated
                    mutated = True
                result = {'outcome':state}
            parts[group] = {**choose_prior(previous.get(group),result), 'group':group,
                            'revision':item['sha256'],'recovery_checked':True}
            if group == 'timing':
                parts[group]['limited_checked'] = True
        if mutated:
            conn.execute('UPDATE analyses SET payload=?,updated_at=? WHERE track_id=? AND input_sha256=?',
                         (db.encode(analysis),db.utcnow(),row['id'],row['sha256']))
        return ev.pack_receipts(list(parts.values()))


async def check(worker,job,item,authorize):
    prior, snapshot = await worker.io(start_snapshot,worker.settings,job,item)
    errors, responses = {}, {}
    if snapshot:
        row,meta,analysis,groups = snapshot
        if worker.providers is None:
            worker.providers = Providers(worker.settings,metrics=worker.metrics)
        with authorization(authorize), provider_attempts.input_revision(item['sha256']):
            for group,key in groups.items():
                authorize()
                if not worker.settings.external_metadata:
                    errors[group] = {'outcome':'source_disabled'}
                    continue
                try:
                    if group == 'cover':
                        provider_policy.check(worker.settings,'musicbrainz','metadata','derived_analysis')
                        responses[group] = await lookup_release(worker.providers, key, meta, authorize)
                    else:
                        options = None
                        if key != 'cached':
                            provider_policy.check(worker.settings,'lrclib','lyrics','derived_analysis')
                            query = {k:scalar(meta['tags'],k) for k in ('title','artist','album')}
                            ids = ev.renewable_ids(c for c in analysis.get('candidates', [])
                                if c.get('provider')=='lrclib' and (c.get('match') or {}).get('state')=='matching_metadata'
                                and (c.get('usage') or {}).get('allow_fetch') and (c.get('usage') or {}).get('candidate_id') == c.get('id'))
                            if len(ids) > 32:
                                errors[group] = {'outcome':'candidate_limit'}
                                continue
                            options = await worker.providers.lyrics(query,meta['duration'],recovery_ids=ids)
                        responses[group] = await worker.io(compare_references,worker.settings,row,meta,analysis,options)
                except ProviderError as exc:
                    problem = ev.source_failure(worker,job,{'group':group,'revision':item['sha256']},exc)
                    if exc.code in ('provider_cooldown','rate_limited'):
                        # Keep the input binding for an automatic or explicit retry.
                        if prior.get(group,{}).get('timing'):
                            problem['timing'] = prior[group]['timing']
                        prior[group] = problem
                        return ev.pack_receipts(list(prior.values()))
                    errors[group] = problem
                except media.MediaError as exc:
                    if exc.code in ('cancelled','media_cancelled') or exc.code.startswith('authorization_'):
                        raise
                    errors[group] = {'outcome':'source_restricted' if exc.code=='provider_policy_denied' else 'invalid_cover',
                                     'code':exc.code}
    return await worker.io(commit,worker.settings,job,item,responses,errors,authorize)


def recovered(conn, settings, job, payload, active):
    if job['state'] not in ('succeeded', 'completed_with_errors') or not payload.get('recovery'):
        raise security.error(409, 'preparation_stale', 'Дождитесь завершения поиска по каталогам.')
    busy, retired = fields.active_tracks(conn), catalog_sources.completed_sources(conn)
    tokens, albums, covers = {}, 0, 0
    rows = conn.execute(ev.FIELD_RESULTS + """SELECT t.*,a.payload FROM checks c
        JOIN tracks t ON t.id=c.item_key AND t.is_current=1 AND t.sha256=c.revision
        JOIN analyses a ON a.track_id=t.id AND a.input_sha256=t.sha256
        WHERE json_extract(c.receipt,'$.group')='cover'
        AND json_extract(c.receipt,'$.outcome') IN ('album_found','front_found')
        ORDER BY t.id""", (job['id'],))
    for row in rows:
        meta, analysis = json.loads(row['metadata']), json.loads(row['payload'])
        if (excluded_artist(meta, payload['recovery']['exclude']) or ev.excluded(row, meta, analysis)
                or row['id'] in tokens):
            continue
        proof = verified(conn, row, meta, analysis)
        if analysis.get('catalog_recovery') and not proof:
            continue
        checked = fields.evaluate(settings, conn, row, active, busy=busy, retired=retired)
        changes = {v['field'] for v in checked['changes']}
        if (not checked['ready'] or not checked['publication']['eligible']
                or not changes or not changes <= {'album', 'cover'}
                or 'album' in changes and not proof
                or 'cover' in changes and proof and not proof[2]):
            continue
        tokens[row['id']] = checked['token']
        albums += 'album' in changes
        covers += 'cover' in changes
        if len(tokens) >= 200:
            break
    return {'tokens': tokens, 'albums': albums, 'covers': covers}


def install(app, settings):
    @app.get('/api/preparation/{run_id}/evidence/recovery')
    def preview(run_id: uuid.UUID, request: Request, exclude_artist: str = Query('', max_length=256)):
        active = security.require_session(request, settings, owner_only=True)
        with db.connect(settings.db_path) as conn:
            conn.execute('BEGIN')
            job, payload = context(conn, settings, run_id, active)
            return plan(conn, settings, job, payload, exclude_artist)[0]

    @app.post('/api/preparation/{run_id}/evidence/recovery', status_code=202)
    def launch(run_id: uuid.UUID, request: Request, selection: Selection):
        active = security.require_session(request, settings, True, owner_only=True)
        with db.transaction(settings.db_path) as conn:
            job, payload = context(conn, settings, run_id, active)
            return submit(conn, settings, job, payload, selection)

    @app.get('/api/preparation/{run_id}/evidence/recovered')
    def changes(run_id: uuid.UUID, request: Request):
        active = security.require_session(request, settings, owner_only=True)
        with db.connect(settings.db_path) as conn:
            conn.execute('BEGIN')
            job, payload = context(conn, settings, run_id, active)
            return recovered(conn, settings, job, payload, active)
