"""Revision-bound checks for the saved folder manifest. No audio is sent to a catalog."""
import json
import time
import uuid

from fastapi import Query, Request

from . import (audio_check, automatic_quality, catalog_sources, confirmed_fields as fields, db,
               enrichment_gaps, field_policy, media, preparation, provider_policy,
               security, webhooks)
from .providers import Providers, ProviderError, embedded_recording_id, lyric_candidate, musicbrainz_candidate, normalized, scalar

KIND = 'collection_evidence'
PROFILE = 'collection-evidence-v1'
INSTRUMENTAL = 'c031ed4f-c9bb-4394-8cf5-e8ce4db512ae'
EVIDENCE_VERSION = 4
# The first result keeps the original wire and storage format. A file contributes
# once to job progress and once to each applicable field's report.
FIELD_RESULTS = """WITH completed AS (
    SELECT item_key,result FROM job_items WHERE job_id=?1 AND state='succeeded'
), checks(item_key,revision,receipt) AS (
    SELECT item_key,json_extract(result,'$.revision'),result FROM completed
    UNION ALL
    SELECT completed.item_key,json_extract(completed.result,'$.revision'),other.value
        FROM completed JOIN json_each(completed.result,'$.additional') other
) """


def receipts(result):
    if not result or not result.get('group'):
        return []
    primary = {k:v for k,v in result.items() if k != 'additional'}
    return [primary, *result.get('additional', [])]


def pack_receipts(parts):
    primary = parts[0].copy()
    if len(parts) > 1:
        primary['additional'] = parts[1:]
    due = max((part.get('retry_at', 0) for part in parts), default=0)
    if due:
        primary['retry_at'] = due
    return primary


def renewable_ids(options):
    ids = set()
    for c in options:
        usage = c.get('usage') or {}
        key = str(c.get('id','')).removeprefix('lrclib:')
        if (key.isascii() and key.isdecimal() and len(key)<=12 and usage.get('provider')=='lrclib'
                and usage.get('allow_cache') and usage.get('allow_derived_analysis') and usage.get('cache_ttl',0)>0):
            ids.add(int(key))
    return sorted(ids)


def expired_timing(analysis):
    if not (analysis.get('alignment_usage') or analysis.get('alignment')) or not analysis.get('asr'):
        return []
    return renewable_ids(c for c in analysis.get('candidates',[]) if c.get('provider')=='lrclib'
        and c.get('transient_only') and c.get('instrumental_claim') is False
        and (c.get('match') or {}).get('state')=='matching_metadata')


def transcript_references(conn, row, analysis):
    """Recover only the IDs of expired candidates for an independent transcript.

    A subtitle search hit need not have had timed lyrics. The response still
    has to pass the same metadata, duration, language and line checks.
    """
    asr = analysis.get('asr') or {}
    if (analysis.get('alignment') or analysis.get('alignment_usage')
            or not (asr.get('words') or any(s.get('words') for s in asr.get('segments') or []))
            or asr.get('input_sha256') != row['sha256']):
        return []
    exact = [c for c in analysis.get('candidates', []) if c.get('provider') == 'lrclib'
             and (c.get('match') or {}).get('state') == 'matching_metadata']
    if any(c.get('instrumental_claim') is True for c in exact):
        return []
    eligible = []
    for candidate in exact:
        usage = candidate.get('usage') or {}
        key = candidate.get('id')
        if (candidate.get('kind') == 'lyrics' and candidate.get('transient_only') is True
                and candidate.get('instrumental_claim') is False and usage.get('allow_fetch') is True
                and isinstance(key, str) and key.startswith('lrclib:') and usage.get('candidate_id') == key
                and usage.get('origin') == 'provider_acquired' and usage.get('data_type') == 'lyrics'):
            eligible.append(candidate)
    keys = renewable_ids(eligible)
    if not keys or audio_check.candidates(conn, row, analysis, set()) != []:
        return []
    rights = provider_policy.rule(conn, 'lrclib', 'lyrics')
    if (not all(rights.get('allow_' + op) for op in ('fetch', 'cache', 'derived_analysis'))
            or rights.get('cache_ttl', 0) <= 0 or not automatic_quality.inference_bound(conn, row, asr)):
        return []
    return keys


def transcript_key(analysis, ids):
    return audio_check.digest([analysis['asr'], ids])


def retry_plan(conn, identity, *, bindings=None):
    groups = {}
    def include(track_id, group):
        groups.setdefault(track_id,set()).add(group)
    for r in conn.execute(FIELD_RESULTS + """SELECT c.item_key,json_extract(c.receipt,'$.group') AS g FROM checks c
            JOIN tracks t ON t.id=c.item_key AND t.is_current=1 AND t.sha256=c.revision
            WHERE (json_extract(c.receipt,'$.outcome')='source_unavailable'
                AND json_extract(c.receipt,'$.code') IN ('provider_cooldown','rate_limited','artwork_busy'))
                OR (json_extract(c.receipt,'$.group')='instrumental' AND json_extract(c.receipt,'$.outcome')='source_restricted')""",(identity,)):
        include(r['item_key'],r['g'])
    version = conn.execute("SELECT json_extract(payload,'$.evidence_version') FROM jobs WHERE id=?",(identity,)).fetchone()
    if version and (version[0] or 0) >= EVIDENCE_VERSION:
        return groups, []
    # v3 checked multiple fields but missed expired lyrics for transcriptions
    # without any earlier alignment. Preserve every completed comparison.
    transcript_only = bool(version and version[0] == 3)
    run = preparation.load(conn)
    job = conn.execute("SELECT payload,auth_epoch FROM jobs WHERE id=?",(identity,)).fetchone()
    payload = json.loads(job['payload'])
    current_scan = (run.get('scan_id') and run.get('id') == payload.get('run_id') and run.get('state') == 'review'
                    and run.get('epoch') == job['auth_epoch'] and run.get('root') == payload['root'])
    if transcript_only and not current_scan:
        return {}, []
    # Before v3, cover short-circuited both lyric checks. Only revisit actual
    # candidate groups missing from a successful receipt for this same revision.
    for r in conn.execute("""SELECT i.item_key,i.result,t.id,t.status,t.sha256,t.metadata,a.payload
            FROM job_items i JOIN tracks t ON t.id=i.item_key AND t.is_current=1
            AND t.sha256=json_extract(i.result,'$.revision') JOIN analyses a ON a.track_id=t.id
            AND a.input_sha256=t.sha256 WHERE i.job_id=? AND i.state='succeeded'
            AND json_extract(i.result,'$.group') IN ('cover','skipped')
            AND EXISTS(SELECT 1 FROM json_each(a.payload,'$.candidates') c WHERE json_extract(c.value,'$.provider')='lrclib'
                AND json_extract(c.value,'$.match.state')='matching_metadata')""",(identity,)):
        checked = {receipt['group'] for receipt in receipts(json.loads(r['result']))}
        if transcript_only and checked & {'timing', 'instrumental'}:
            continue
        meta, analysis = json.loads(r['metadata']), json.loads(r['payload'])
        if transcript_only:
            if (not excluded(r, meta, analysis) and 'synced_lyrics' in enrichment_gaps.missing_fields(meta)
                    and (ids := transcript_references(conn, r, analysis))):
                include(r['item_key'], 'timing')
                if bindings is not None:
                    bindings[r['item_key']] = transcript_key(analysis, ids)
            continue
        for group in scopes(r, meta, analysis, conn=conn):
            if group not in checked:
                include(r['item_key'],group)
    # v2 also omitted files with embedded art, missing lyrics and missing tags
    # from its payload entirely. Add only exact revisions in the original scan.
    added = []
    if current_scan:
        frozen = {item['track_id'] for item in payload['items']}
        added = list(manifest(conn, run['scan_id'], exclude=frozen, previously_omitted=True,
                              transcript_only=transcript_only))
    if version and version[0] in (2, 3):
        return groups, added
    # A v1-only correction can also re-open a primary recording identity.
    for r in conn.execute("""SELECT i.item_key,json_extract(i.result,'$.group') AS g,t.metadata,a.payload FROM job_items i JOIN tracks t ON i.item_key=t.id
            AND t.is_current=1 AND t.sha256=json_extract(i.result,'$.revision') JOIN analyses a ON a.track_id=t.id
            AND a.input_sha256=t.sha256 WHERE i.job_id=? AND i.state='succeeded'
            AND json_extract(i.result,'$.outcome') IN ('identity_unknown','edition_unconfirmed')
            AND EXISTS (SELECT 1 FROM json_each(a.payload,'$.candidates') c WHERE json_extract(c.value,'$.transient_only')=1
            AND json_extract(c.value,'$.identification')='audio_fingerprint' AND json_extract(c.value,'$.match.state')='fingerprint_match'
            AND json_extract(c.value,'$.tags') IS NULL)""",(identity,)):
        meta = json.loads(r['metadata'])
        if embedded_recording_id(meta) and bound_recording(conn,meta,json.loads(r['payload'])):
            if meta.get('has_art') or scalar(meta.get('tags',{}),'album'):
                include(r['item_key'],r['g'])
    return groups, added


def review_id(run_id):
    return str(uuid.uuid5(uuid.UUID(str(run_id)), PROFILE))


def excluded(row, meta, analysis):
    return (row['status'] in {'missing', 'conflict', 'error'} or meta.get('input_error') or meta.get('critical_conflicts')
            or meta.get('cue_album_image') or meta.get('format') == 'cue'
            or not enrichment_gaps.individual_music(meta, row['sha256'])
            or any(analysis.get(k) for k in ('possible_mix', 'multiple_recordings', 'critical_conflicts', 'unresolved_conflicts')))


def scopes(row, meta, analysis, *, conn=None):
    if excluded(row,meta,analysis):
        return []
    missing = enrichment_gaps.missing_fields(meta)
    groups = ['cover'] if 'cover' in missing else []
    if 'synced_lyrics' not in missing:
        return groups
    options = [c for c in analysis.get('candidates', []) if c.get('provider') == 'lrclib']
    exact = [c for c in options if (c.get('match') or {}).get('state') == 'matching_metadata']
    if (any(c.get('lrc') for c in exact) or expired_timing(analysis)
            or (conn is not None and transcript_references(conn, row, analysis))):
        groups.append('timing')
    elif (exact and all(c.get('instrumental_claim') is True for c in exact)
            and not any(c.get('lrc') or c.get('plain_lyrics') for c in options)):
        groups.append('instrumental')
    return groups


def bound_recording(conn, metadata, analysis):
    embedded = embedded_recording_id(metadata)
    matches, _, error = fields.recording(conn, analysis, metadata)
    if error and error != 'recording_unconfirmed':
        return None
    ids = {c['recording_id'] for c in matches}
    if embedded:
        ids.add(embedded)
    # An embedded ID cannot overrule a contradictory saved fingerprint.
    for candidate in analysis.get('candidates', []):
        if candidate.get('identification') != 'audio_fingerprint' or (candidate.get('match') or {}).get('state') != 'fingerprint_match':
            continue
        # Cleanup removes the entire tags object on expiry. Missing text supplies
        # no comparison. A surviving conflicting ID still vetoes the embedded ID.
        redact = embedded and candidate.get('transient_only') and 'tags' not in candidate
        if not redact and any(normalized(scalar(metadata.get('tags', {}), k)) != normalized(scalar(candidate.get('tags', {}), k))
                              for k in ('title', 'artist')):
            return None
        if candidate.get('provider') == 'acoustid' and candidate.get('recording_id') and ids and candidate['recording_id'] not in ids:
            return None
    return next(iter(ids)) if len(ids) == 1 else None


def performance(doc, identity, metadata):
    if not isinstance(doc, dict) or doc.get('id') != identity:
        return 'identity_unknown'
    query = {k: scalar(metadata['tags'], k) for k in ('title', 'artist')}
    candidate = musicbrainz_candidate(doc, query, metadata['duration'], False)
    if candidate['match']['state'] != 'matching_metadata':
        return 'identity_conflict'
    relations = doc.get('relations') or []
    if any('vocal' in str(rel.get('type', '')).lower() and rel.get('target-type') == 'artist' for rel in relations):
        return 'vocal_credit'
    works = [rel for rel in relations if rel.get('target-type') == 'work' and rel.get('type') == 'performance']
    if not works:
        return 'no_performance_evidence'
    def explicit(rel):
        attributes = rel.get('attributes') or []
        if not rel.get('work', {}).get('id') or 'partial' in attributes or 'medley' in attributes:
            return False
        return ('instrumental' in attributes and
                (rel.get('attribute-ids') or {}).get('instrumental', INSTRUMENTAL) == INSTRUMENTAL)
    return 'instrumental_confirmed' if all(explicit(rel) for rel in works) else 'no_performance_evidence'


def read_input(conn, item):
    row = conn.execute('SELECT * FROM tracks WHERE id=? AND sha256=? AND is_current=1',
                       (item['track_id'], item['sha256'])).fetchone()
    if not row:
        raise media.MediaError('conflict', 'Версия файла изменилась')
    saved = conn.execute('SELECT payload,updated_at FROM analyses WHERE track_id=? AND input_sha256=?',
                         (row['id'], row['sha256'])).fetchone()
    return row, json.loads(row['metadata']), json.loads(saved['payload']) if saved else {}, saved


def instrumental_claims(analysis):
    return [c for c in analysis.get('candidates', []) if c.get('provider') == 'lrclib'
            and c.get('instrumental_claim') is True and (c.get('match') or {}).get('state') == 'matching_metadata']


def source_failure(worker, job, result, exc):
    result.update(outcome='source_unavailable', code=exc.code)
    if exc.code in ('provider_cooldown','rate_limited'):
        breaker = json.loads(db.setting(worker.settings.db_path,'provider_breaker:'+exc.provider,'{}'))
        due = max(time.time()+10, breaker.get('until',time.time()+60))
        if due < json.loads(job['payload']).get('evidence_deadline',0):
            result['retry_at'] = due
    return result


def inspect_groups(settings, item, job_id):
    with db.connect(settings.db_path) as conn:
        conn.execute('BEGIN')
        row, meta, analysis, saved = read_input(conn, item)
        skipped = [({'group':'skipped','outcome':'no_evidence'}, None, None)]
        blocked = excluded(row,meta,analysis) or ((meta.get('cue_export') or meta.get('audio_export'))
                and row['id'] in catalog_sources.completed_sources(conn))
        binding = item.get('timing_reference')
        if blocked and not binding:
            return skipped
        previous = conn.execute('SELECT result FROM job_items WHERE job_id=? AND item_key=?',
                                (job_id,row['id'])).fetchone()
        retained = {}
        for part in receipts(json.loads(previous['result']) if previous else {}):
            if part.get('revision') != row['sha256'] or part.get('recheck'):
                continue
            if part['outcome'] == 'source_unavailable' and part.get('code') in ('provider_cooldown','rate_limited','artwork_busy'):
                continue
            part.pop('retry_at', None)
            retained[part['group']] = part
        if binding:
            # An omitted timing check must never turn into a new classification.
            # Keep previous cover evidence even if the reference was revoked.
            ids = [] if blocked else transcript_references(conn, row, analysis)
            if (not ids or transcript_key(analysis, ids) != binding
                    or 'synced_lyrics' not in enrichment_gaps.missing_fields(meta)):
                reason = 'field_locked' if 'lrc' in field_policy.load(conn, row['id'])['locks'] else 'evidence_changed'
                prior = [(v, None, None) for k, v in retained.items() if k not in ('skipped', 'timing')]
                return [*prior, ({'group':'timing','outcome':reason}, None, None)]
            groups = list(item['retry_fields'])
            if 'cover' in retained and 'cover' not in groups:
                groups.insert(0, 'cover')
        else:
            groups = scopes(row, meta, analysis, conn=conn)
        if groups:
            provider_policy.require_track(settings, row, 'derived_analysis', conn=conn)
        # A previously confirmed instrumental may be the reason lyrics are no
        # longer missing when a sibling field resumes after a provider pause.
        if enrichment_gaps.verified_instrumental(meta):
            proof = meta['instrumental_evidence']
            if proof.get('job_id') == job_id:
                retained['instrumental'] = {'group':'instrumental','outcome':'instrumental_confirmed',
                                            'recording_id':proof['recording_id'],'revision':row['sha256']}
            if 'instrumental' in retained:
                groups.append('instrumental')
        elif 'synced_lyrics' in enrichment_gaps.missing_fields(meta):
            # The prior report remains valid for this unchanged audio even if a
            # cached reference expires while a different provider is cooling down.
            groups.extend(group for group in ('timing','instrumental') if group in retained and group not in groups)
        result = []
        for group in groups:
            if group in retained:
                result.append((retained[group], None, None))
            else:
                result.append(inspect_group(conn, row, meta, analysis, saved, group))
        return result or skipped


def inspect_group(conn, row, meta, analysis, saved, group):
    from .edition_artwork import edition_id
    result = {'group':group,'outcome':'no_evidence'}
    lock = 'cover' if group == 'cover' else 'lrc'
    if lock in field_policy.load(conn, row['id'])['locks']:
        return {**result,'outcome':'field_locked'}, None, None
    if group == 'timing':
        texts = audio_check.candidates(conn, row, analysis, set())
        asr = analysis.get('asr') or {}
        if not texts:
            result['outcome'] = 'reference_unavailable'
            ids = expired_timing(analysis) or transcript_references(conn, row, analysis)
            if (ids and texts is not None and automatic_quality.inference_bound(conn,row,asr)):
                return result, ids, {'meta':meta}
        elif not automatic_quality.inference_bound(conn, row, asr) or (audio_check.language(texts) == 'ru' and
                (asr.get('engine'), asr.get('language')) != ('gigaam', 'ru')):
            result['outcome'] = 'asr_unavailable'
        else:
            detail = audio_check.compare(texts, asr, meta['duration'], detailed=True)
            result.update(outcome=detail.get('classification', detail['state']), timing=detail)
        return result, None, None
    if group == 'cover':
        release = edition_id(conn, row, meta, analysis)
        reference = bound_recording(conn, meta, analysis) if not release and scalar(meta.get('tags',{}),'album') else None
        result['outcome'] = 'edition_unconfirmed'
        return result, release or reference, {'discover':not release,'meta':meta,'revision':saved['updated_at'] if saved else None}
    # An LRCLIB label is an invitation to check the recording, never a decision in itself.
    if meta.get('lyrics') or meta.get('lrc') or (automatic_quality.inference_bound(conn, row, analysis.get('asr') or {})
            and (analysis.get('asr') or {}).get('text', '').strip()):
        result['outcome'] = 'vocal_evidence'
        return result, None, None
    ref = bound_recording(conn, meta, analysis)
    if not ref:
        result['outcome'] = 'identity_unknown'
    claims = instrumental_claims(analysis)
    refresh = []
    if not any(fields.permitted(conn,c,('cache','derived_analysis')) for c in claims):
        # Renew only an expired receipt with an originally permitted use.
        refresh = renewable_ids(claims)
    return result, ref, {'meta':meta,'refresh':refresh}


async def fresh_lyric(worker, key, meta, authorize):
    provider_policy.check(worker.settings,'lrclib','lyrics','derived_analysis')
    provider_policy.check(worker.settings,'lrclib','lyrics','cache')
    authorize()
    doc = await worker.providers.get('lrclib','https://lrclib.net/api/get/'+str(key))
    authorize()
    if not isinstance(doc,dict) or doc.get('id') != key or type(doc.get('instrumental')) is not bool:
        return None
    candidate = lyric_candidate(doc,{k:scalar(meta['tags'],k) for k in ('title','artist')},meta['duration'])
    return candidate if candidate and candidate['match']['state']=='matching_metadata' else None


def compare_fresh(settings,item,texts):
    with db.connect(settings.db_path) as conn:
        row, meta, analysis, _ = read_input(conn,item)
        if item.get('timing_reference'):
            ids = transcript_references(conn, row, analysis)
            if not ids or transcript_key(analysis, ids) != item['timing_reference']:
                return {'outcome':'evidence_changed'}
            provider_policy.require_track(settings, row, 'derived_analysis', conn=conn)
        if 'timing' not in scopes(row,meta,analysis,conn=conn) or audio_check.candidates(conn,row,analysis,set()) is None:
            return {'outcome':'evidence_changed'}
        asr = analysis.get('asr') or {}
        if (not automatic_quality.inference_bound(conn,row,asr) or
                (audio_check.language(texts)=='ru' and (asr.get('engine'),asr.get('language'))!=('gigaam','ru'))):
            return {'outcome':'asr_unavailable'}
        detail = audio_check.compare(texts,asr,meta['duration'],detailed=True)
        return {'outcome':detail.get('classification',detail['state']),'timing':detail}


async def check_item(worker, job, item):
    def authorize():
        worker.authorize_grant(job)
        if worker.cancelled(job['id']):
            raise media.MediaError('cancelled', 'Проверка остановлена')
    authorize()
    from .worker import root_identity
    if await worker.io(root_identity, worker.settings.work_root) != json.loads(job['payload'])['root']:
        raise media.MediaError('conflict', 'Папка коллекции изменилась')
    if item.get('recovery'):
        from . import evidence_recovery
        return await evidence_recovery.check(worker, job, item, authorize)
    checks = await worker.io(inspect_groups, worker.settings, item, job['id'])
    parts = []
    for result, identity, context in checks:
        authorize()
        result['revision'] = item['sha256']
        try:
            part = await check_group(worker,job,item,result,identity,context,authorize)
        except ProviderError as exc:
            part = source_failure(worker,job,result,exc)
        except media.MediaError as exc:
            if result['group'] == 'cover' and exc.code == 'artwork_busy' and exc.retryable:
                authorize()
                part = {**result,'outcome':'source_unavailable','code':exc.code}
                retry_at = time.time() + 10
                if retry_at < json.loads(job['payload']).get('evidence_deadline',0):
                    part['retry_at'] = retry_at
            elif exc.code == 'provider_policy_denied':
                part = {**result,'outcome':'source_restricted','code':exc.code}
            else:
                raise
        parts.append(part)
    return pack_receipts(parts)


async def check_group(worker, job, item, result, identity, context, authorize):
    if not identity:
        return result
    if worker.providers is None:
        worker.providers = Providers(worker.settings, metrics=worker.metrics)
    proof = None
    if result['group'] == 'cover' and context['discover']:
        from .edition_artwork import discover
        if not worker.settings.external_metadata:
            result['outcome'] = 'source_disabled'
            return result
        provider_policy.check(worker.settings,'musicbrainz','metadata','derived_analysis')
        proof = await discover(worker.providers, identity, context['meta'], authorize)
        if not proof:
            return result
        identity = proof['release_id']
    if result['group'] == 'cover':
        from .edition_artwork import library_front
        try:
            local = await worker.io(library_front, worker.settings, identity)
        except media.MediaError as exc:
            if exc.code != 'cover_conflict':
                raise
            result['outcome'] = exc.code
            return result
        if local:
            result['outcome'] = await worker.io(save_cover, worker.settings, item, identity, context['revision'], local, authorize, proof)
            result['source'] = 'library'
            return result
    if not worker.settings.external_metadata:
        result['outcome'] = 'source_disabled'
        return result
    if result['group'] == 'timing':
        from .providers import matching_timed_lyrics
        texts = set()
        for key in identity:
            c = await fresh_lyric(worker,key,context['meta'],authorize)
            if c and matching_timed_lyrics(c):
                texts.add(c['lrc'])
        if texts:
            result.update(await worker.io(compare_fresh,worker.settings,item,sorted(texts)))
    elif result['group'] == 'instrumental':
        provider_policy.check(worker.settings, 'musicbrainz', 'metadata', 'derived_analysis')
        url = 'https://' + worker.settings.musicbrainz_host + '/ws/2/recording/' + identity
        doc = await worker.providers.get('musicbrainz', url, {'fmt': 'json', 'inc': 'artist-credits+artist-rels+work-rels'})
        authorize()
        meta = context['meta']
        result.update(outcome=performance(doc, identity, meta), recording_id=identity)
        if result['outcome'] == 'instrumental_confirmed':
            fresh = None
            if context['refresh']:
                key = context['refresh'][0]
                fresh = await fresh_lyric(worker,key,meta,authorize)
                if not fresh or fresh['instrumental_claim'] is not True or fresh['plain_lyrics'] or fresh['lrc']:
                    result['outcome'] = 'evidence_changed'
                    return result
            result['outcome'] = await worker.io(save_instrumental, worker.settings, item, identity, authorize, fresh, job['id'])
    else:
        try:
            cover = await worker.providers.cover(identity)
        except media.MediaError as exc:
            if exc.code != 'invalid_cover':
                raise
            authorize()
            return {**result,'outcome':'invalid_cover'}
        authorize()
        result['outcome'] = await worker.io(save_cover, worker.settings, item, identity, context['revision'], cover, authorize, proof) if cover else 'no_front'
    return result


def save_instrumental(settings, item, identity, authorize, fresh=None, job_id=None):
    authorize()
    with db.transaction(settings.db_path) as conn:
        row, meta, analysis, _ = read_input(conn, item)
        if ('instrumental' not in scopes(row, meta, analysis) or meta.get('lyrics') or meta.get('lrc')
                or bound_recording(conn, meta, analysis) != identity
                or (analysis.get('asr') or {}).get('text', '').strip()
                or 'lrc' in field_policy.load(conn, row['id'])['locks']):
            return 'evidence_changed'
        provider_policy.check(settings,'musicbrainz','metadata','cache')
        claims = instrumental_claims(analysis)
        if fresh and fresh['id'] in {c['id'] for c in claims}:
            claims = [*claims,{**fresh,'usage':provider_policy.candidate_usage(conn,fresh)}]
        allowed = next((c for c in claims if fields.permitted(conn,c,('cache','derived_analysis'))), None)
        if not allowed:
            return 'source_restricted'
        meta['instrumental_evidence'] = {'profile':PROFILE,'file_sha256':row['sha256'],'recording_id':identity,'job_id':job_id,
                                        'sources':['lrclib','musicbrainz'],'lyrics_source_id':allowed['id'],'checked_at':db.utcnow()}
        conn.execute('UPDATE tracks SET metadata=? WHERE id=? AND sha256=? AND is_current=1',
                     (db.encode(meta),row['id'],row['sha256']))
    return 'instrumental_confirmed'


def save_cover(settings, item, identity, revision, cover, authorize, proof=None):
    from .edition_artwork import edition_id
    authorize()
    with db.transaction(settings.db_path) as conn:
        row, meta, analysis, saved = read_input(conn, item)
        if proof:
            attestation = {**proof,'provider':'musicbrainz','kind':'metadata','file_sha256':row['sha256'],
                           'id':'mb-release:'+identity,'source_url':'https://musicbrainz.org/release/'+identity}
            attestation['usage'] = provider_policy.candidate_usage(conn,attestation)
            analysis['verified_catalog_edition'] = attestation
        if (not saved or saved['updated_at'] != revision or 'cover' not in scopes(row, meta, analysis)
                or 'cover' in field_policy.load(conn,row['id'])['locks'] or edition_id(conn, row, meta, analysis) != identity
                or cover.get('release_id') != identity or meta.get('has_art')):
            return 'edition_changed'
        usage = cover.get('usage') or provider_policy.candidate_usage(conn, cover)
        cover = {**cover, 'usage': usage}
        if not fields.permitted(conn, cover, ('cache', 'embed', 'derived_analysis')):
            return 'source_restricted'
        existing = [c for c in analysis.get('candidates', []) if c.get('provider') == 'coverartarchive'
                    and c.get('release_id') == identity and c.get('cover') and fields.permitted(conn, c)]
        if any(field_policy.normalized_value('cover', c['cover']) != field_policy.normalized_value('cover', cover['cover']) for c in existing):
            return 'cover_conflict'
        if not existing:
            kept = [c for c in analysis['candidates'] if c.get('id') != cover['id']]
            if len(kept) >= 128:
                return 'candidate_limit'
            analysis['candidates'] = [*kept, cover]
            provider_policy.register_values(conn, cover, usage)
        if not existing or proof:
            conn.execute('UPDATE analyses SET payload=?,updated_at=? WHERE track_id=? AND input_sha256=?',
                         (db.encode(analysis), db.utcnow(), row['id'], row['sha256']))
        return 'front_found'

def manifest(conn, scan, *, exclude=(), previously_omitted=False, transcript_only=False):
    retained = catalog_sources.completed_sources(conn)
    rows = conn.execute("""SELECT t.id,t.relative_path,t.sha256,t.metadata,t.status
        FROM settings p JOIN json_each(p.value) m JOIN tracks t ON t.id=json_extract(m.value,'$[0]')
        AND t.sha256=json_extract(m.value,'$[1]') AND t.is_current=1
        WHERE p.key GLOB ? AND (NOT json_extract(t.metadata,'$.has_art') OR
        COALESCE(json_extract(t.metadata,'$.lrc'),'')='') ORDER BY t.id""", ('fill_page:' + scan + ':*',))
    for row in rows:
        meta = json.loads(row['metadata'])
        if (row['id'] in exclude or row['id'] in retained or row['status'] in {'error','missing','conflict'} or meta.get('input_error')
                or not enrichment_gaps.individual_music(meta, row['sha256'])):
            continue
        need = enrichment_gaps.missing_fields(meta)
        item = {'track_id': row['id'], 'relative_path': row['relative_path'], 'sha256': row['sha256']}
        if 'cover' in need or need == ['synced_lyrics']:
            if previously_omitted:
                continue
        elif 'synced_lyrics' in need:
            saved = conn.execute('SELECT payload FROM analyses WHERE track_id=? AND input_sha256=?',
                                 (row['id'],row['sha256'])).fetchone()
            if not saved:
                continue
            analysis = json.loads(saved['payload'])
            if transcript_only:
                if excluded(row, meta, analysis) or not (ids := transcript_references(conn, row, analysis)):
                    continue
                item.update(timing_reference=transcript_key(analysis, ids), retry_fields=['timing'])
            elif not scopes(row, meta, analysis, conn=conn):
                continue
        else:
            continue
        yield item


def install(app, settings):
    from . import evidence_recovery
    evidence_recovery.install(app, settings)

    @app.post('/api/preparation/{run_id}/evidence', status_code=202)
    def start(run_id: uuid.UUID, request: Request):
        from .worker import root_identity
        active = security.require_session(request, settings, True, owner_only=True)
        identity = review_id(run_id)
        with db.transaction(settings.db_path) as conn:
            run = preparation.load(conn)
            if (run.get('id') != str(run_id) or run.get('state') != 'review' or not run.get('autofill')
                    or run.get('epoch') != active['auth_epoch'] or run.get('root') != root_identity(settings.work_root)):
                raise security.error(409, 'preparation_stale', 'Обновите завершённый отчёт папки.')
            if conn.execute('SELECT 1 FROM jobs WHERE id=? AND auth_epoch=?', (identity, run['epoch'])).fetchone():
                return {'job_id': identity}
            if not webhooks.can_accept(conn):
                raise security.error(409, 'preparation_unavailable', 'Дождитесь свободного места в очереди.')
            items = list(manifest(conn, run['scan_id']))
            if not items:
                raise security.error(409, 'no_candidates', 'В этом списке нет записей для проверки.')
            stamp = db.utcnow()
            conn.execute("""INSERT INTO jobs(id,kind,state,stage,payload,total,created_at,updated_at,auth_epoch)
                VALUES(?,?,'queued','pending',?,?,?,?,?)""", (identity,KIND,db.encode({'items':items,'run_id':run['id'],
                'root':run['root'],'params':{},'evidence_version':EVIDENCE_VERSION,'evidence_deadline':time.time()+3600}),len(items),stamp,stamp,run['epoch']))
            db.event(conn,'job_created',{'job_id':identity,'kind':KIND})
        return {'job_id': identity}

    @app.post('/api/preparation/{run_id}/evidence/retry', status_code=202)
    def retry(run_id: uuid.UUID, request: Request, expected_round: int = Query(ge=0)):
        from .worker import root_identity
        active = security.require_session(request, settings, True, owner_only=True)
        identity = review_id(run_id)
        with db.transaction(settings.db_path) as conn:
            run = preparation.load(conn)
            job = conn.execute('SELECT * FROM jobs WHERE id=? AND kind=? AND auth_epoch=?',
                               (identity,KIND,active['auth_epoch'])).fetchone()
            if (not job or run.get('id')!=str(run_id) or run.get('state')!='review'
                    or run.get('root')!=root_identity(settings.work_root) or run.get('epoch')!=active['auth_epoch']):
                raise security.error(409,'preparation_stale','Обновите отчёт папки.')
            payload = json.loads(job['payload'])
            current_round = payload.get('review_round',0)
            if current_round == expected_round+1:
                return {'job_id':identity,'round':current_round}
            if (current_round != expected_round or job['cancel_requested'] or payload.get('pause_requested')
                    or job['state'] not in ('succeeded','completed_with_errors') or not webhooks.can_accept(conn)):
                raise security.error(409,'preparation_unavailable','Обновите состояние проверки.')
            # Keep the frozen inputs, previous result and every conclusive row.
            bindings = {}
            groups, added = retry_plan(conn, identity, bindings=bindings)
            count = len(groups) + len(added)
            if not count:
                raise security.error(409,'no_candidates','Нет доступных повторных проверок.')
            for track_id, selected in groups.items():
                old = conn.execute('SELECT result FROM job_items WHERE job_id=? AND item_key=?',(identity,track_id)).fetchone()
                parts = receipts(json.loads(old['result']))
                for part in parts:
                    if part['group'] in selected:
                        part['recheck'] = True
                conn.execute("UPDATE job_items SET state='deferred',result=? WHERE job_id=? AND item_key=?",
                             (db.encode(pack_receipts(parts)),identity,track_id))
            for item in payload['items']:
                key = item['track_id']
                if key in bindings:
                    item.update(timing_reference=bindings[key], retry_fields=sorted(groups[key]))
            payload['items'].extend(added)
            payload.update(review_round=current_round+1,evidence_version=EVIDENCE_VERSION,evidence_deadline=time.time()+3600)
            payload.pop('retry_at',None)
            conn.execute("""UPDATE jobs SET state='queued',stage='pending',completed=completed-?,total=total+?,updated_at=?,
                            payload=?,error=NULL WHERE id=?""",(len(groups),len(added),db.utcnow(),db.encode(payload),identity))
            db.event(conn,'job_resumed',{'job_id':identity,'kind':KIND,'count':count,'round':current_round+1})
        return {'job_id':identity,'round':current_round+1}

    @app.get('/api/preparation/{run_id}/evidence')
    def report(run_id: uuid.UUID, request: Request, group: str = Query('timing', pattern='^(timing|cover|instrumental)$'),
               offset: int = Query(0,ge=0)):
        active = security.require_session(request, settings, owner_only=True)
        identity = review_id(run_id)
        with db.connect(settings.db_path) as conn:
            conn.execute('BEGIN')
            job = conn.execute("""SELECT state,stage,total,completed,failed,COALESCE(json_extract(payload,'$.review_round'),0) AS round,
                                  json_type(payload,'$.recovery') AS recovery,
                                  json_extract(payload,'$.retry_at') AS retry_at FROM jobs WHERE id=? AND auth_epoch=? AND kind=?""",
                               (identity,active['auth_epoch'],KIND)).fetchone()
            if not job:
                return {'state':'idle', 'items':[], 'counts':{}}
            counts = {}
            for r in conn.execute(FIELD_RESULTS + """SELECT json_extract(receipt,'$.group') AS g,json_extract(receipt,'$.outcome') AS o,
                    COUNT(*) AS n FROM checks GROUP BY g,o""",(identity,)):
                if r['g'] and r['g'] != 'skipped':
                    counts.setdefault(r['g'],{})[r['o']] = r['n']
            items = []
            for r in conn.execute(FIELD_RESULTS + """SELECT c.item_key,c.receipt,t.relative_path FROM checks c LEFT JOIN tracks t ON t.id=c.item_key
                    WHERE json_extract(c.receipt,'$.group')=?2 ORDER BY t.relative_path,c.item_key LIMIT 20 OFFSET ?3""",(identity,group,offset)):
                part = json.loads(r['receipt'])
                part.pop('additional',None)
                items.append({'track_id':r['item_key'],'file':r['relative_path'], **part})
            retryable = 0
            if job['state'] in ('succeeded','completed_with_errors'):
                groups, added = retry_plan(conn,identity)
                retryable = len(groups) + len(added)
            return {**dict(job),'recovery':bool(job['recovery']),'job_id':identity,'counts':counts,'items':items,'retryable':retryable}

    @app.get('/api/preparation/{run_id}/evidence/covers')
    def applicable(run_id: uuid.UUID, request: Request):
        active = security.require_session(request, settings, owner_only=True)
        identity = review_id(run_id)
        with db.connect(settings.db_path) as conn:
            conn.execute('BEGIN')
            job = conn.execute('SELECT state FROM jobs WHERE id=? AND auth_epoch=? AND kind=?',
                               (identity,active['auth_epoch'],KIND)).fetchone()
            if not job or job['state'] not in ('succeeded','completed_with_errors'):
                raise security.error(409,'preparation_stale','Дождитесь завершения проверки.')
            rows = conn.execute(FIELD_RESULTS + """SELECT t.* FROM checks c JOIN tracks t ON t.id=c.item_key AND t.is_current=1
                    AND t.sha256=c.revision WHERE json_extract(c.receipt,'$.group')='cover'
                    AND json_extract(c.receipt,'$.outcome')='front_found' ORDER BY t.id""",(identity,))
            busy, retired = fields.active_tracks(conn), catalog_sources.completed_sources(conn)
            tokens = {}
            for row in rows:
                plan = fields.evaluate(settings, conn, row, active, busy=busy, retired=retired)
                if plan['ready'] and [v['field'] for v in plan['changes']] == ['cover']:
                    tokens[row['id']] = plan['token']
                    if len(tokens) == 200:
                        break
            return {'tokens':tokens}
