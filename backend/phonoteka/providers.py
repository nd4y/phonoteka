"""Bounded asynchronous public metadata providers. Results are proposals, not truth."""
import asyncio
import base64
from contextlib import asynccontextmanager, contextmanager, ExitStack
from contextvars import ContextVar
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
from pathlib import Path
import re
import random
import time
import unicodedata
from urllib.parse import urlsplit

import httpx
from . import db, media, provider_policy,provider_attempts, processing_activity
from .telemetry import Metrics, provider_operation

POLICY_VERSION = 'public-v1'
USER_AGENT = 'Phonoteka/0.2 (https://github.com/nd4y/phonoteka; personal music catalog)'
HOSTS = {'www.youtube.com','beta.musicbrainz.org','musicbrainz.org','lrclib.net','coverartarchive.org','archive.org','api.acoustid.org','www.theaudiodb.com','r2.theaudiodb.com','api.discogs.com'}
INTERVAL = {'youtube':3.0,'musicbrainz':1.1,'lrclib':1.0,'coverartarchive':1.1,'acoustid':.4,'shazam':10.0,'theaudiodb':2.1,'discogs':1.1}
GET_DEADLINE_SECONDS = 90
REQUEST_AUTHORIZATION=ContextVar('provider_request_authorization',default=None)
RELEASE_ID = re.compile(r'[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}')
LYRICS_QUERY_PROFILE = 'lrclib-free-text-v1'
CREDIT_QUERY_PROFILE = 'lrclib-featured-credit-v1'
RECORDING_ID = re.compile(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}')

def retry_after_seconds(value, fallback=60):
    """Honor delta-seconds and HTTP-date without shortening a server's pause."""
    try:
        raw=(value or '').strip()
        seconds=float(int(raw)) if raw.isdigit() else parsedate_to_datetime(raw).timestamp()-time.time()
        if not math.isfinite(seconds):seconds=fallback
    except (ValueError,TypeError,OverflowError):
        seconds=fallback
    seconds=max(1,seconds)
    return seconds+random.uniform(0,min(30,seconds*.25))


@contextmanager
def authorization(authorize):
    """Keep a job's grant attached to nested adapters and async retries."""
    token=REQUEST_AUTHORIZATION.set(authorize)
    try:yield
    finally:REQUEST_AUTHORIZATION.reset(token)


def normalized(value):
    return ' '.join(re.findall(r'[^\W_]+', unicodedata.normalize('NFKC', str(value)).casefold()))


def scalar(tags, key):
    value = tags.get(key, '')
    return str(value[0] if isinstance(value, list) and value else value or '')


def embedded_recording_id(meta):
    tags = meta.get('tags', {})
    value = tags.get('musicbrainz_trackid')
    ids = value if isinstance(value, list) else [value]
    if len(ids) != 1 or not isinstance(ids[0], str):
        return None
    identity = ids[0].strip().lower()
    duration = meta.get('duration')
    if (RECORDING_ID.fullmatch(identity) and type(duration) in (int, float) and 3 <= duration <= 21600
            and all(normalized(scalar(tags, field)) for field in ('title', 'artist'))):
        return identity
    return None


def query_tags(meta, relative):
    tags = {k:scalar(meta.get('tags',{}), k) for k in ('title','artist','album')}
    provenance = 'embedded'
    if not tags['title']:
        title = re.sub(r'^\s*\d+[. _-]+','',Path(relative).stem).strip()
        parts = re.split(r'\s+-\s+',title,maxsplit=1)
        if len(parts)==2 and not tags['artist']:
            tags['artist'],title=parts
        tags['title']=title
        provenance='filename_hint'
    return tags,provenance


def assess(query, title, artist, expected_duration, duration):
    title_match=normalized(query['title'])==normalized(title)
    artist_match=normalized(query['artist'])==normalized(artist)
    delta=abs(float(duration)-float(expected_duration)) if duration and expected_duration else None
    reasons=[]
    if not title_match: reasons.append('title_differs')
    if not artist_match: reasons.append('artist_differs')
    if delta is None: reasons.append('duration_unknown')
    elif delta>2: reasons.append('duration_differs')
    return {'state':'matching_metadata' if not reasons else 'needs_review','reasons':reasons,'duration_delta':delta,'title_similarity':round(SequenceMatcher(None,normalized(query['title']),normalized(title)).ratio(),3)}


def album_candidates(recordings, album):
    """Expose recording releases as selectable album fields, never a track title."""
    releases={}
    for recording in recordings:
        for release in recording.get('releases',[]):
            identity=release.get('id','');title=release.get('title','').strip()
            if not re.fullmatch(r'[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}',identity) or not title:continue
            if album and normalized(title)!=normalized(album):continue
            releases.setdefault(identity,release)
    choices=[]
    for identity,release in sorted(releases.items(),key=lambda item:(item[1].get('status')!='Official',item[1].get('date') or '9999',item[0]))[:8]:
        tags={'album':release['title'],'musicbrainz_albumid':identity}
        if re.fullmatch(r'\d{4}(?:-\d{2}){0,2}',release.get('date','')):tags['date']=release['date']
        choices.append({'id':'mb-release:'+identity,'provider':'musicbrainz','kind':'release',
            'title':release['title'],'tags':tags,'release_id':identity,
            'source_url':'https://musicbrainz.org/release/'+identity,'identification':'text_search',
            'match':{'state':'needs_review','reasons':['confirm_release']}})
    return choices


def release_entry(row):
    artwork = row.get('cover-art-archive')
    return {'id': row['id'], 'title': row.get('title', ''), 'date': row.get('date', ''),
            'country': row.get('country', ''), 'status': row.get('status', ''),
            'front_available': isinstance(artwork, dict) and artwork.get('front') is True}


_FEATURED = r'(?:feat(?:uring)?|ft)\.?\s+'
_FEATURED_SUFFIX = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r'(.+?)\s*\(\s*' + _FEATURED + r'([^()\[\]]+)\s*\)',
    r'(.+?)\s*\[\s*' + _FEATURED + r'([^()\[\]]+)\s*\]',
    r'(.+?)\s+' + _FEATURED + r'([^()\[\]]+)',
))


def featured_credit(query):
    """Keep the main artist, guest credit and version text distinct."""
    parts = []
    for field in ('title', 'artist'):
        value = query.get(field)
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
        if not isinstance(value, str) or not 0 < len(value.strip()) <= 512:
            return None
        parts.append(value.strip())
    guest = None
    for i, part in enumerate(parts):
        for pattern in _FEATURED_SUFFIX:
            match = pattern.fullmatch(part)
            if match:
                if guest is not None:
                    return None
                parts[i], guest = (value.strip() for value in match.groups())
                break
    if not guest or any(re.search(r'(?<!\w)' + _FEATURED, v, re.I) for v in (*parts, guest)):
        return None
    if not all(normalized(v) for v in (*parts, guest)):
        return None
    return (*parts, guest)


def lyric_search_profile(query):
    return CREDIT_QUERY_PROFILE if featured_credit(query) else LYRICS_QUERY_PROFILE


def lyric_candidate(row, query, duration):
    if not isinstance(row, dict) or type(row.get('id')) is not int:
        return None
    source_duration = row.get('duration')
    if type(source_duration) not in (int, float) or not math.isfinite(source_duration) or source_duration <= 0:
        source_duration = None
    match = assess(query, row.get('trackName', ''), row.get('artistName', ''), duration, source_duration)
    requested = featured_credit(query)
    if requested and (actual := featured_credit({'title': row.get('trackName'), 'artist': row.get('artistName')})):
        # Normalize the role marker and its placement, never drop a performer or edition qualifier.
        def credit_key(parts):
            return tuple(' '.join(unicodedata.normalize('NFKC', part).casefold().split()) for part in parts)
        if credit_key(requested) == credit_key(actual):
            match = assess({'title': requested[0], 'artist': requested[1]}, actual[0], actual[1], duration, source_duration)
    lrc = row.get('syncedLyrics')
    if isinstance(lrc, str) and lrc.strip():
        try:
            doc = media.parse_lrc(lrc)
            if not doc['complete'] or any(line['start_ms'] > duration * 1000 + 1000 for line in doc['lines']):
                match['reasons'].append('lyrics_out_of_range')
        except media.MediaError:
            match['reasons'].append('invalid_lyrics')
    else:
        lrc = ''
    if match['reasons']:
        match['state'] = 'needs_review'
    return {'id': 'lrclib:' + str(row['id']), 'provider': 'lrclib', 'kind': 'lyrics',
            'title': row.get('trackName'), 'artist': row.get('artistName'), 'album': row.get('albumName'),
            'duration': source_duration, 'lrc': lrc, 'plain_lyrics': row.get('plainLyrics') or '',
            'instrumental_claim': bool(row.get('instrumental')), 'match': match,
            'source_url': 'https://lrclib.net/api/get/' + str(row['id']),
            'identification': 'text_search', 'timing_verified': False}


def matching_timed_lyrics(candidate):
    return (bool(candidate['lrc']) and not candidate['instrumental_claim']
            and candidate['match']['state'] == 'matching_metadata')



def _recovery_row(row, expected_id):
    # Distinguish a negative instrumental claim from a missing flag. A mismatched
    # response cannot stand in for an expired exact reference.
    return (isinstance(row, dict) and type(row.get('id')) is int and 0 < row['id'] < 10**12
            and (expected_id is None or row['id'] == expected_id)
            and type(row.get('instrumental')) is bool
            and all(isinstance(row.get(k), str) and 0 < len(row[k].strip()) <= 512
                    for k in ('trackName', 'artistName'))
            and all(row.get(k) is None or isinstance(row[k], str)
                    for k in ('albumName', 'syncedLyrics', 'plainLyrics'))
            and (row.get('duration') is None or type(row['duration']) in (int, float)
                 and 0 <= row['duration'] <= 86400))


def musicbrainz_candidate(row, query, duration, restrict_album):
    identity = row['id']
    artist = ''.join(x.get('name', x.get('artist', {}).get('name', '')) + x.get('joinphrase', '')
                     for x in row.get('artist-credit', []))
    seconds = (row.get('length') or 0) / 1000
    releases = [{key: value.get(key, '') for key in ('id', 'title', 'date', 'country', 'status')}
                for value in row.get('releases', []) if value.get('id')]
    if restrict_album:
        releases = [release for release in releases if normalized(release['title']) == normalized(query['album'])]
        if not releases:
            return None
    return {'id': 'mb:' + identity, 'provider': 'musicbrainz', 'kind': 'metadata', 'recording_id': identity,
            'tags': {'title': row.get('title', ''), 'artist': artist, 'musicbrainz_trackid': identity},
            'duration': seconds, 'match': assess(query, row.get('title', ''), artist, duration, seconds),
            'releases': releases[:15], 'source_url': 'https://musicbrainz.org/recording/' + identity,
            'identification': 'text_search'}


class ProviderError(Exception):
    def __init__(self, code, provider, message):
        super().__init__(message);self.code=code;self.provider=provider


class Providers:
    def __init__(self, settings, transport=None, metrics=None):
        self.settings=settings
        self.metrics=metrics or Metrics('worker')
        self.client=httpx.AsyncClient(timeout=httpx.Timeout(20,connect=8),limits=httpx.Limits(max_connections=4,max_keepalive_connections=4),headers={'User-Agent':USER_AGENT},transport=transport,follow_redirects=False)
        self.locks={};self.next={};self.intervals={};self.request_locks={};self.semaphore=asyncio.Semaphore(4)
        self.transient=False

    async def close(self): await self.client.aclose()

    def unavailable(self, provider):
        previous=json.loads(db.setting(self.settings.db_path,'provider_breaker:'+provider,'{}'))
        failures=min(6,previous.get('failures',0)+1)
        db.set_setting(self.settings.db_path,'provider_breaker:'+provider,db.encode({'until':time.time()+min(1200,60*2**(failures-1)),'reason':'provider_unavailable','failures':failures}))

    def reserve(self, provider, operation='metadata',revision=None,kind=None):
        try:return provider_attempts.reserve(self.settings,provider,operation,revision,kind)
        except provider_attempts.UsageError as exc:
            raise ProviderError(exc.code,provider,'Лимит запросов или журнала попыток исчерпан') from exc

    async def throttle(self, provider,operation='metadata',revision=None,kind=None):
        lock=self.locks.setdefault(provider,asyncio.Lock())
        async with lock:
            delay=self.next.get(provider,0)-time.monotonic()
            if delay>0: await asyncio.sleep(delay)
            # A waiter may have entered before the preceding response set a
            # shared cooldown. Recheck at admission, before spending/sending.
            breaker=json.loads(await asyncio.to_thread(db.setting,self.settings.db_path,'provider_breaker:'+provider,'{}'))
            if breaker.get('until',0)>time.time():
                raise ProviderError('provider_cooldown',provider,'Источник попросил выдержать паузу перед следующим запросом')
            authorize=REQUEST_AUTHORIZATION.get()
            if authorize:await asyncio.to_thread(authorize)
            interval=INTERVAL.get(provider,1)
            if provider=='shazam':interval=max(interval,float(await asyncio.to_thread(db.setting,self.settings.db_path,'provider_interval:shazam','10')))
            self.intervals[provider]=interval
            self.next[provider]=time.monotonic()+interval
        return await asyncio.to_thread(self.reserve,provider,operation,revision,kind)

    @asynccontextmanager
    async def request_slot(self,provider,operation='metadata',revision=None,kind=None):
        # Rate admission must be adjacent to the real request. Throttling before
        # waiting for a connection lets a backlog burst when slow slots clear.
        # Waiters for one slow provider must not occupy every global HTTP slot.
        # Keep its lock through the whole response and durable outcome. Starting
        # the next gap at completion also prevents a late DB stall from allowing
        # several pre-admitted requests onto the wire together.
        with ExitStack() as waiting:
            waiting.enter_context(processing_activity.stage('provider_admission', provider))
            async with self.request_locks.setdefault(provider,asyncio.Lock()):
                async with self.semaphore:
                    attempt=await self.throttle(provider,operation,revision,kind)
                    waiting.close()
                    try:yield attempt
                    finally:
                        self.next[provider]=max(self.next.get(provider,0),time.monotonic()+self.intervals.get(provider,INTERVAL.get(provider,1)))

    @asynccontextmanager
    async def request(self,provider,operation,method,url,*,revision=None,input_kind=None,authorize=None,**kwargs):
        async with self.request_slot(provider,operation,revision,input_kind) as attempt:
            sent=False;response=None
            try:
                data_type='metadata' if operation=='fingerprint' else operation
                await asyncio.to_thread(provider_policy.check,self.settings,provider,data_type,'fetch')
                authorize=authorize or REQUEST_AUTHORIZATION.get()
                if authorize:await asyncio.to_thread(authorize)
                await asyncio.to_thread(provider_attempts.mark_sent,self.settings,attempt['id']);sent=True
                with processing_activity.stage('provider_http', provider) as measured:
                    async with self.client.stream(method,url,**kwargs) as response:
                        measured['http_status'] = response.status_code
                        processing_activity.checkpoint(1, 'responses')
                        yield response
            except (ProviderError,ValueError,media.MediaError) as exc:
                code='invalid_response' if isinstance(exc,ValueError) else 'response_too_large' if getattr(exc,'code',None)=='response_too_large' else 'rate_limited' if getattr(exc,'code',None)=='rate_limited' else 'provider_rejected' if getattr(exc,'code',None)=='provider_unauthorized' else 'provider_error'
                if not sent and isinstance(exc,media.MediaError) and (exc.code.startswith('authorization_') or exc.code=='cancelled'):
                    code='not_sent'
                await asyncio.shield(asyncio.to_thread(provider_attempts.finish,self.settings,attempt['id'],'failed',code,response.status_code if response else None))
                raise
            except BaseException as exc:
                if sent:provider_attempts.unknown_in_request()
                await asyncio.shield(asyncio.to_thread(provider_attempts.finish,self.settings,attempt['id'],'unknown_outcome' if sent else 'failed','cancelled_outcome_unknown' if sent and isinstance(exc,asyncio.CancelledError) else 'network_outcome_unknown' if sent else 'not_sent',response.status_code if response else None))
                if sent and isinstance(exc,httpx.HTTPError):
                    raise ProviderError('unknown_outcome',provider,'Исход отправленного запроса неизвестен; автоматический повтор отключен') from exc
                raise
            else:
                status=response.status_code
                outcome='no_match' if status==404 or response.extensions.get('phonoteka_no_match') or provider=='youtube' and status in {400,401,403,410} else 'succeeded'
                await asyncio.to_thread(provider_attempts.finish,self.settings,attempt['id'],outcome,'not_found' if outcome=='no_match' else 'response_received',status)

    @provider_operation('metadata')
    @processing_activity.provider_lookup
    async def get(self, provider, url, params=None, *, binary=False, headers=None):
        with provider_attempts.request_scope() as attempt_state:
            try:
                # HTTPX timeouts cover individual network phases. A slow but
                # continuously streaming response also has a finite lifetime.
                async with asyncio.timeout(GET_DEADLINE_SECONDS):
                    return await self._get(provider,url,params,binary=binary,headers=headers)
            except TimeoutError as exc:
                code='unknown_outcome' if attempt_state['unknown'] else 'provider_unavailable'
                raise ProviderError(code,provider,'Истек общий срок запроса; отправленная попытка не повторяется автоматически') from exc

    async def _get(self, provider, url, params=None, *, binary=False, headers=None):
        kind='cover' if binary else 'lyrics' if provider=='lrclib' else 'provenance' if provider=='youtube' else 'metadata'
        try: usage=await asyncio.to_thread(provider_policy.check,self.settings,provider,kind,'fetch')
        except media.MediaError as exc:raise ProviderError(exc.code,provider,exc.message) from exc
        key=hashlib.sha256(db.encode([POLICY_VERSION,usage['policy_version'],url,params,binary]).encode()).hexdigest()
        cached=await asyncio.to_thread(db.fetchone,self.settings.db_path,'SELECT payload FROM provider_cache WHERE key=? AND expires>?',(key,time.time())) if usage['allow_cache'] and not self.transient else None
        if cached:
            self.metrics.cache_hits.labels(provider).inc()
            return json.loads(cached['payload'])
        breaker=json.loads(await asyncio.to_thread(db.setting,self.settings.db_path,'provider_breaker:'+provider,'{}'))
        if breaker.get('until',0)>time.time(): raise ProviderError('provider_cooldown',provider,'Источник временно отключен после повторных ошибок')
        target=url
        for attempt in range(3):
            try:
                for redirect in range(5):
                    host=urlsplit(target).hostname or ''
                    if headers and host!=urlsplit(url).hostname:
                        raise ProviderError('unsafe_provider_url',provider,'Переадресация авторизованного запроса запрещена')
                    if urlsplit(target).scheme!='https' or (host not in HOSTS and not host.endswith('.archive.org')):
                        raise ProviderError('unsafe_provider_url',provider,'Источник вернул запрещенный адрес')
                    async with self.request(provider,kind,'GET',target,params=params if target==url else None,headers=headers) as response:
                        if response.status_code in (301,302,303,307,308):
                            target=str(response.url.join(response.headers.get('location','')))
                            continue
                        if response.status_code==404 or (provider=='youtube' and response.status_code in {400,401,403,410}): data=None;break
                        if response.status_code in (401,403): raise ProviderError('provider_unauthorized',provider,'Источник отклонил доступ')
                        if response.status_code in (429,503):
                            reason='rate_limited' if response.status_code==429 else 'provider_unavailable'
                            seconds=retry_after_seconds(response.headers.get('retry-after'))
                            await asyncio.to_thread(db.set_setting,self.settings.db_path,'provider_breaker:'+provider,db.encode({'until':time.time()+seconds,'reason':reason}))
                            raise ProviderError('rate_limited' if response.status_code==429 else 'provider_cooldown',provider,'Источник попросил выдержать паузу перед следующим запросом')
                        if response.status_code>=500: raise ProviderError('provider_unavailable',provider,'Источник временно недоступен: HTTP '+str(response.status_code))
                        if response.status_code!=200: raise ProviderError('provider_error',provider,'Неожиданный ответ источника')
                        content=bytearray();limit=5*1024**2 if binary else 2*1024**2
                        async for chunk in response.aiter_bytes():
                            content.extend(chunk)
                            processing_activity.checkpoint(len(content), 'bytes')
                            if len(content)>limit: raise ProviderError('response_too_large',provider,'Ответ источника превышает лимит')
                        data=base64.b64encode(content).decode() if binary else json.loads(content)
                        if data==[] or isinstance(data,dict) and (data.get('recordings')==[] or data.get('images')==[]):
                            response.extensions['phonoteka_no_match']=True
                        break
                else: raise ProviderError('redirect_limit',provider,'Слишком много перенаправлений')
                await asyncio.to_thread(db.set_setting,self.settings.db_path,'provider_breaker:'+provider,'{}')
                await asyncio.to_thread(self.cache,key,provider,data,kind)
                return data
            except (httpx.HTTPError,ValueError) as exc:
                if attempt==2: raise ProviderError('provider_unavailable',provider,'Ошибка сети или формата ответа: '+type(exc).__name__) from exc
            except ProviderError as exc:
                if exc.code!='provider_unavailable' or attempt==2: raise
            await asyncio.sleep(2**(attempt+1))
        raise ProviderError('provider_unavailable',provider,'Источник недоступен')

    def cache(self,key,provider,data,kind=None):
        kind=kind or ('lyrics' if provider=='lrclib' else 'provenance' if provider=='youtube' else 'metadata')
        usage=provider_policy.get_rule(self.settings,provider,kind)
        if self.transient or not usage['allow_cache'] or usage['cache_ttl']<=0:return
        with db.transaction(self.settings.db_path) as conn:
            conn.execute('DELETE FROM provider_cache WHERE expires<?',(time.time(),))
            # Cap total entries, including large artwork, without unbounded growth.
            if conn.execute('SELECT COUNT(*) FROM provider_cache').fetchone()[0]>=4000:
                conn.execute('DELETE FROM provider_cache WHERE key IN (SELECT key FROM provider_cache ORDER BY expires LIMIT 100)')
            payload=db.encode(data)
            # A byte budget also bounds artwork; SQLite pages are reused after eviction.
            while (conn.execute('SELECT COALESCE(SUM(length(CAST(payload AS BLOB))),0) FROM provider_cache').fetchone()[0]+len(payload.encode()))>256*1024**2:
                conn.execute('DELETE FROM provider_cache WHERE key IN (SELECT key FROM provider_cache ORDER BY expires LIMIT 100)')
            conn.execute('INSERT OR REPLACE INTO provider_cache VALUES(?,?,?,?)',(key,provider,payload,time.time()+min(usage['cache_ttl'],86400 if data is None else 7*86400)))

    async def musicbrainz(self, query, duration, *, restrict_album=False, recording_id=None, exact_only=False):
        def escape(value): return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])',r'\\\1',value[:180])
        url = 'https://' + self.settings.musicbrainz_host + '/ws/2/recording'
        if isinstance(recording_id, str) and RECORDING_ID.fullmatch(recording_id) and not restrict_album:
            data = await self.get('musicbrainz', url + '/' + recording_id,
                                  {'fmt': 'json', 'inc': 'artist-credits+releases'})
            if data is not None:
                if not isinstance(data, dict) or data.get('id') != recording_id:
                    raise ProviderError('provider_error', 'musicbrainz', 'Каталог вернул другой идентификатор записи')
                item = musicbrainz_candidate(data, query, duration, False)
                return [{**item, 'identification': 'recording_id_lookup'}]
        if exact_only:
            return []
        q='recording:"'+escape(query['title'])+'"'
        if query['artist']: q+=' AND artist:"'+escape(query['artist'])+'"'
        if restrict_album: q+=' AND release:"'+escape(query['album'])+'"'
        base = 'https://' + self.settings.musicbrainz_host + '/ws/2/'
        data=await self.get('musicbrainz',base+'recording',{'query':q,'fmt':'json','limit':8})
        candidates=[]
        browsed = False
        for row in (data or {}).get('recordings',[])[:8]:
            artist=''.join(x.get('name',x.get('artist',{}).get('name',''))+x.get('joinphrase','') for x in row.get('artist-credit',[]))
            match=assess(query,row.get('title',''),artist,duration,(row.get('length') or 0)/1000)
            releases = [release_entry(value) for value in row.get('releases', []) if value.get('id')]
            truncated = len(releases) >= 15
            incomplete = None
            if restrict_album:
                key = normalized(query['album'])
                releases = [release for release in releases if normalized(release['title']) == key]
                if (not browsed and (truncated or not releases) and match['state'] == 'matching_metadata'
                        and RELEASE_ID.fullmatch(row['id'])):
                    browsed = True
                    try:
                        linked = await self.get('musicbrainz', base + 'release',
                                                {'recording': row['id'], 'fmt': 'json',
                                                 'status': 'official', 'limit': 25})
                    except ProviderError as exc:
                        incomplete = exc.code
                    else:
                        linked = linked if isinstance(linked, dict) else {}
                        by_id = {release['id']: release for release in releases}
                        for value in linked.get('releases', [])[:25]:
                            if (isinstance(value, dict) and RELEASE_ID.fullmatch(str(value.get('id', '')))
                                    and value.get('status') == 'Official'
                                    and normalized(value.get('title', '')) == key):
                                by_id[value['id']] = release_entry(value)
                        releases = list(by_id.values())
                        # An expanded lookup is discovery; never turn a
                        # previously incomplete list into proof of uniqueness.
                        truncated = True
                if not releases and not incomplete:
                    continue
            candidates.append({'id':'mb:'+row['id'],'provider':'musicbrainz','kind':'metadata','recording_id':row['id'],'tags':{'title':row.get('title',''),'artist':artist,'musicbrainz_trackid':row['id']},'duration':(row.get('length') or 0)/1000,'match':match,'releases':releases[:40 if restrict_album else 15],'releases_truncated':truncated,'source_url':'https://musicbrainz.org/recording/'+row['id'],'identification':'text_search',
                               **({'search_incomplete': incomplete} if incomplete else {})})
        return candidates

    def acoustid_recording_id(self, candidate):
        if (not candidate or candidate.get('provider') != 'acoustid'
                or candidate.get('identification') != 'audio_fingerprint'
                or (candidate.get('match') or {}).get('state') != 'fingerprint_match'):
            return None
        score, identity = candidate.get('score'), candidate.get('recording_id')
        if type(score) not in (int, float) or not .98 <= score <= 1 or not RECORDING_ID.fullmatch(str(identity)):
            return None
        with db.connect(self.settings.db_path) as conn:
            usage = candidate.get('usage')
            if usage is not None:
                if not isinstance(usage, dict) or usage.get('provider') != 'acoustid' or not all(
                        provider_policy._allowed(conn, usage, operation) for operation in ('cache', 'derived_analysis')):
                    return None
            elif not provider_policy.rule(conn, 'acoustid', 'metadata').get('allow_derived_analysis'):
                return None
        return identity

    async def lyrics(self, query, duration, *, expanded_only=False, recovery_ids=None):
        if recovery_ids is not None and expanded_only:
            raise ValueError('Recovery requires the complete lyrics search')
        base = 'https://lrclib.net/api/'
        named = {'track_name': query['title'], 'artist_name': query['artist']}
        attempts = []
        if not expanded_only:
            if query.get('album') and query.get('artist') and 1 <= duration <= 3600:
                attempts.append(('get', {**named, 'album_name': query['album'], 'duration': round(duration)}))
            attempts.append(('search', named))
        if normalized(query['title']) and normalized(query['artist']) and 1 <= duration <= 3600:
            phrase = ' '.join(normalized(query[field])[:180] for field in ('title', 'artist'))
            credit = featured_credit(query)
            if not expanded_only or not credit:
                attempts.append(('search', {'q': phrase}))
            if credit:
                attempts.append(('search', {'track_name': credit[0], 'artist_name': credit[1]}))
        if recovery_ids is not None:
            if query.get('album'):
                # Album search can find variants whose duration was rounded
                # differently. Always rank against the original duration.
                attempts.append(('search', {**named, 'album_name': query['album']}))
            return await self._recover_lyrics(query, duration, base, attempts, recovery_ids)
        candidates = {}
        for endpoint, params in attempts:
            try:
                response = await self.get('lrclib', base + endpoint, params)
            except ProviderError as exc:
                if not candidates:
                    raise
                for candidate in candidates.values():
                    candidate['search_incomplete'] = exc.code
                break
            rows = response if isinstance(response, list) else [response]
            for row in rows[:20]:
                candidate = lyric_candidate(row, query, duration)
                if candidate:
                    candidates.setdefault(candidate['id'], candidate)
            if any(matching_timed_lyrics(value) for value in candidates.values()):
                break
        return sorted(candidates.values(), key=lambda value: (
            not matching_timed_lyrics(value), len(value['match']['reasons']), not bool(value['lrc']),
            value['match']['duration_delta'] or 0))[:8]

    async def _recover_lyrics(self, query, duration, base, attempts, ids):
        """Collect bounded variants for review without the normal first-hit shortcut."""
        if (not isinstance(ids, (list, tuple)) or len(ids) > 32
                or any(type(key) is not int or not 0 < key < 10**12 for key in ids)):
            raise ProviderError('invalid_reference', 'lrclib', 'Неверный список идентификаторов текста')
        requests = [('get/' + str(key), None, key) for key in sorted(set(ids))]
        requests.extend((endpoint, params, None) for endpoint, params in attempts)
        candidates = {}
        incomplete = None
        for endpoint, params, expected in requests:
            try:
                response = await self.get('lrclib', base + endpoint, params)
            except ProviderError as exc:
                if not candidates or exc.code in {'rate_limited', 'provider_cooldown', 'provider_policy_denied'}:
                    raise
                incomplete = exc.code
                break
            if response is None:  # A 404 is a completed lookup with no result.
                continue
            if endpoint == 'search':
                if not isinstance(response, list):
                    incomplete = 'invalid_response'
                    continue
                rows = response[:20]
                if len(response) >= 20:
                    # A full page may conceal another edition or vocal version.
                    incomplete = incomplete or 'search_truncated'
            else:
                rows = [response]
            for row in rows:
                if not _recovery_row(row, expected):
                    incomplete = 'invalid_response'
                    continue
                # Search variants are retrieval hints, never matching criteria.
                candidate = lyric_candidate(row, query, duration)
                key = candidate['id']
                if key in candidates and candidates[key] != candidate:
                    incomplete = 'reference_changed'
                elif key not in candidates and len(candidates) >= 32:
                    incomplete = incomplete or 'search_truncated'
                else:
                    candidates[key] = candidate
        if incomplete:
            if not candidates:
                raise ProviderError(incomplete, 'lrclib', 'Источник вернул неполные данные для сверки')
            for candidate in candidates.values():
                candidate['search_incomplete'] = incomplete
        return sorted(candidates.values(), key=lambda value: (
            not matching_timed_lyrics(value), len(value['match']['reasons']),
            not bool(value['lrc']), value['match']['duration_delta'] or 0, value['id']))

    async def cover(self, release_id):
        if not re.fullmatch('[0-9a-fA-F-]{36}',release_id): raise ProviderError('invalid_release','coverartarchive','Неверный идентификатор релиза')
        url='https://coverartarchive.org/release/'+release_id
        doc=await self.get('coverartarchive',url)
        fronts=[x for x in (doc or {}).get('images',[]) if x.get('front') and x.get('approved')]
        if not fronts: return None
        image=fronts[0].get('thumbnails',{}).get('500') or fronts[0].get('image')
        if not image: return None
        raw=await self.get('coverartarchive',image.replace('http://','https://',1),binary=True)
        if not raw: return None
        mime,_,_=media._cover(base64.b64decode(raw))
        return {'id':'caa:'+release_id,'provider':'coverartarchive','kind':'cover','cover':'data:'+mime+';base64,'+raw,'release_id':release_id,'source_url':url,'match':{'state':'needs_review','reasons':['confirm_release']}}

    async def analyze(self, meta, relative, identified=None, authorize=lambda:None, *, album_hint=None,
                      lyrics_only=False, expanded_lyrics=False):
        with provider_attempts.input_revision(meta.get('sha256')):
            return await self._analyze(meta,relative,identified,authorize,album_hint=album_hint,
                                       lyrics_only=lyrics_only,expanded_lyrics=expanded_lyrics)

    async def check_embedded_recording(self, meta, relative, identity, authorize):
        """Check the file's own recording reference, retaining candidates for manual review."""
        if identity != embedded_recording_id(meta):
            raise media.MediaError('preparation_stale', 'Идентификатор записи в файле изменился')
        query, _ = query_tags(meta, relative)
        with authorization(authorize), provider_attempts.input_revision(meta['sha256']):
            authorize()
            try:
                candidates = await self.musicbrainz(query, meta['duration'], recording_id=identity, exact_only=True)
                state = 'candidates' if candidates else 'no_match'
                source = {'provider': 'musicbrainz', 'state': state, 'count': len(candidates)}
            except ProviderError as exc:
                if exc.code == 'provider_unavailable':
                    await asyncio.to_thread(self.unavailable, 'musicbrainz')
                candidates, state = [], 'incomplete'
                source = {'provider': 'musicbrainz', 'state': exc.code, 'message': str(exc)}
        return {'input_sha256': meta['sha256'], 'policy': POLICY_VERSION, 'query': query,
                'query_source': 'embedded_recording_id', 'candidates': candidates, 'sources': [source],
                'state': state, 'automatic_apply': False}

    async def _analyze(self, meta, relative, identified=None, authorize=lambda:None, *, album_hint=None,
                       lyrics_only=False, expanded_lyrics=False):
        if lyrics_only and album_hint or expanded_lyrics and not lyrics_only:
            raise media.MediaError('preparation_invalid','Поиск текста не уточняет издание альбома')
        query,provenance=query_tags(meta,relative)
        if album_hint:
            query['album']=album_hint
            provenance='album_hint'
        elif identified:
            identified_query={k:scalar(identified['tags'],k) for k in ('title','artist','album')}
            embedded=meta.get('tags',{})
            if scalar(embedded,'album') and all(scalar(embedded,k) and normalized(scalar(embedded,k))==normalized(identified_query[k]) for k in ('title','artist')):
                identified_query['album']=scalar(embedded,'album')
            query=identified_query
            provenance='audio_fingerprint'
        result={'input_sha256':meta['sha256'],'policy':POLICY_VERSION,'query':query,'query_source':provenance,'candidates':[],'sources':[],'state':'needs_review','automatic_apply':False}
        if meta.get('input_error'):
            result.update(state='invalid_audio',sources=[{'provider':'local','state':'invalid_audio'}]);return result
        if not query['title']:
            result['sources']=[{'provider':p,'state':'insufficient_metadata'} for p in (('lrclib',) if lyrics_only else ('musicbrainz','lrclib'))]
            return result
        searches=[('lrclib',self.lyrics,{'expanded_only': True} if expanded_lyrics else {})] if lyrics_only else [('musicbrainz',self.musicbrainz,{'restrict_album':True})] if album_hint else [
            ('musicbrainz',self.musicbrainz,{}),('lrclib',self.lyrics,{})]
        if not lyrics_only and not album_hint and identified:
            recording_id = await asyncio.to_thread(self.acoustid_recording_id, identified)
            if recording_id:
                searches[0][2]['recording_id'] = recording_id
        for provider,call,options in searches:
            authorize()
            try:
                candidates=await call(query,meta.get('duration',0),**options)
                result['candidates'].extend(candidates)
                incomplete=next((c['search_incomplete'] for c in candidates if c.get('search_incomplete')),None)
                result['sources'].append({'provider':provider,'state':'partial' if incomplete else 'candidates' if candidates else 'no_match','count':len(candidates),**({'reason':incomplete} if incomplete else {})})
            except ProviderError as exc:
                if exc.code=='provider_unavailable':
                    await asyncio.to_thread(self.unavailable,provider)
                result['sources'].append({'provider':provider,'state':exc.code,'message':str(exc)})
            if provider == 'lrclib':
                result['sources'][-1]['query_profile'] = lyric_search_profile(query)
        if lyrics_only:
            result['state']='candidates' if result['candidates'] else 'no_match' if all(x['state']=='no_match' for x in result['sources']) else 'incomplete'
            return result
        matching=[c for c in result['candidates'] if c['kind']=='metadata' and c['match']['state']=='matching_metadata']
        albums=album_candidates(matching,query['album'])
        result['candidates'].extend(albums)
        for source in result['sources']:
            if source['provider']=='musicbrainz':source['album_candidates']=len(albums)
        release_options = {value['id']: value for c in matching for value in c.get('releases', [])
                           if query['album'] and normalized(value['title']) == normalized(query['album'])}
        releases = sorted(release_options, key=lambda identity: (
            release_options[identity].get('front_available') is not True,
            release_options[identity].get('status') != 'Official', identity))
        all_album_titles={normalized(v.get('title','')) for c in matching for v in c.get('releases',[]) if v.get('title')}
        if not query['album'] and len(all_album_titles)==1:
            releases=sorted({c['release_id'] for c in albums})
        embedded_release=scalar(meta.get('tags',{}),'musicbrainz_albumid')
        if not album_hint and re.fullmatch('[0-9a-fA-F-]{36}',embedded_release):
            releases=[embedded_release]+[identity for identity in releases if identity!=embedded_release]
        if not meta.get('has_art') and releases:
            found=0;errors=[];attempted=0
            # Alternative editions are review candidates, never automatic
            # artwork replacement. Cache/pacing/budget still apply per request.
            for release_id in releases[:3]:
                authorize();attempted+=1
                try:
                    art=await self.cover(release_id)
                    if art:result['candidates'].append(art);found+=1
                except (ProviderError, media.MediaError) as exc:
                    errors.append(exc.code)
                    if exc.code in {'rate_limited','provider_cooldown','budget_exhausted','provider_policy_denied'}:break
            result['sources'].append({'provider':'coverartarchive','state':'candidate' if found else errors[0] if errors else 'no_match',
                'count':found,'attempted_releases':attempted,'matching_releases':len(releases),'errors':errors})
        result['state']='candidates' if result['candidates'] else 'no_match' if all(x['state']=='no_match' for x in result['sources']) else 'incomplete' 
        if not album_hint:
            from . import catalogs
            await catalogs.enrich(self,result,query,meta,authorize)
        if result['candidates']:result['state']='candidates'
        return result
