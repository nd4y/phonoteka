"""Renew release evidence for an already identified recording, without editing files."""
import re

from . import confirmed_fields as fields, edition_artwork, field_policy, media, release_review
from .providers import album_candidates, musicbrainz_candidate, normalized, release_entry

_MAX_PAGES = 5
_MAX_LOOKUPS = 3
_ISRC = re.compile(r'[A-Z]{2}[A-Z0-9]{3}[0-9]{7}')


def _inputs(recording, meta, isrc):
    tags = meta.get('tags') or {}
    if (not isinstance(tags, dict) or not isinstance(recording, str) or not fields.UUID.fullmatch(recording)
            or not fields.number(meta.get('duration')) or not 3 <= meta['duration'] <= 21600
            or isrc is not None and (not isinstance(isrc, str) or not _ISRC.fullmatch(isrc))):
        return None
    query = {}
    for key in ('title', 'artist', 'album', 'albumartist', 'tracknumber', 'discnumber',
                'musicbrainz_trackid', 'musicbrainz_albumid', 'musicbrainz_releasetrackid'):
        value = tags.get(key, '')
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
        if key in ('tracknumber', 'discnumber') and type(value) is int:
            value = str(value)
        if not isinstance(value, str) or len(value) > 1024:
            return None
        value = value.strip()
        if key.startswith('musicbrainz_') and value:
            if not fields.UUID.fullmatch(value):
                return None
            value = value.lower()
        if key in ('tracknumber', 'discnumber') and value and not re.fullmatch(r'[0-9]{1,4}(/[0-9]{1,4})?', value):
            return None
        query[key] = value
    if (query['musicbrainz_trackid'] not in ('', recording)
            or any(not normalized(query[k]) for k in ('title', 'artist'))
            or any(query[k] and not normalized(query[k]) for k in ('album', 'albumartist'))):
        return None
    return query


def _recording(doc, recording, query, duration, isrc):
    if (not isinstance(doc, dict) or doc.get('id') != recording
            or not fields.number(doc.get('length')) or doc['length'] <= 0
            or not isinstance(doc.get('title'), str) or not isinstance(doc.get('artist-credit'), list)
            or any(not isinstance(v, dict) for v in doc['artist-credit'])):
        return None
    if isrc and (not isinstance(doc.get('isrcs'), list) or isrc not in doc['isrcs']):
        return None
    try:
        # The recording lookup may embed only the first few releases. Browse separately.
        result = musicbrainz_candidate({**doc, 'releases': []}, query, duration, False)
    except (AttributeError, TypeError, ValueError):
        return None
    if result['match']['state'] == 'matching_metadata':
        return {**result, 'identification': 'recording_id_lookup'}
    return None


async def _editions(get, recording, query):
    """Never infer uniqueness from a truncated browse page or a changing count."""
    seen, choices = set(), {}
    total = None
    for _ in range(_MAX_PAGES):
        page = await get('release', {'recording': recording, 'inc': 'release-groups+artist-credits',
                                     'limit': 100, 'offset': len(seen)})
        if (not isinstance(page, dict) or type(page.get('release-count')) is not int
                or type(page.get('release-offset')) is not int or page['release-offset'] != len(seen)
                or not isinstance(page.get('releases'), list) or not 1 <= len(page['releases']) <= 100
                or total is not None and total != page['release-count']):
            return None
        total = page['release-count']
        if not len(seen) + len(page['releases']) <= total <= 100 * _MAX_PAGES:
            return None
        for row in page['releases']:
            if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                    or not fields.UUID.fullmatch(row['id']) or row['id'].lower() in seen
                    or not isinstance(row.get('title'), str) or not normalized(row['title'])
                    or len(row['title']) > 1000):
                return None
            rid = row['id'].lower()
            seen.add(rid)
            if query['musicbrainz_albumid'] and rid != query['musicbrainz_albumid']:
                continue
            if query['album'] and normalized(row['title']) != normalized(query['album']):
                continue
            if not isinstance(row.get('status'), str) or not row['status']:
                return None
            if row['status'] != 'Official':
                continue
            if not query['album']:
                group = row.get('release-group')
                if (not isinstance(group, dict) or not isinstance(group.get('secondary-types'), list)
                        or not all(isinstance(kind, str) for kind in group['secondary-types'])):
                    return None
                if 'Compilation' in group['secondary-types']:
                    continue
                if (not isinstance(row.get('artist-credit'), list) or not row['artist-credit']
                        or not all(isinstance(c, dict) and (c.get('name') or isinstance(c.get('artist'), dict))
                                   for c in row['artist-credit'])):
                    return None
                artist = normalized(release_review.credit(row['artist-credit']))
                if not artist or artist == 'various artists':
                    return None
                if artist != normalized(query['albumartist'] or query['artist']):
                    return None
            choices[rid] = release_entry({**row, 'id': rid, 'date': row['date'] if isinstance(row.get('date'), str) else '',
                                          'country': row['country'] if isinstance(row.get('country'), str) else ''})
        if len(seen) == total:
            break
    if len(seen) != total or len({normalized(item['title']) for item in choices.values()}) != 1:
        return None
    return dict(sorted(choices.items()))


async def _fronts(providers, ids, authorize):
    covers = []
    digest = None
    for rid in ids:
        authorize()
        try:
            cover = await providers.cover(rid)
            authorize()
            if (not isinstance(cover, dict) or cover.get('id') != 'caa:' + rid
                    or cover.get('kind') != 'cover' or cover.get('provider') != 'coverartarchive'
                    or cover.get('release_id') != rid or not cover.get('cover')):
                return []
            fresh = field_policy.normalized_value('cover', cover['cover'])
        except media.MediaError as exc:
            if exc.code != 'invalid_cover':
                raise
            return []
        if digest and fresh != digest:
            return []
        covers.append(cover)
        digest = fresh
    return covers


async def discover(providers, recording, meta, authorize, *, isrc=None):
    """Return fresh provider candidates only. Caller binds revision and provider policy."""
    if not isinstance(meta, dict):
        return None
    query = _inputs(recording, meta, isrc)
    if not query:
        return None
    base = 'https://' + providers.settings.musicbrainz_host + '/ws/2/'

    async def get(path, params):
        authorize()
        result = await providers.get('musicbrainz', base + path, {'fmt': 'json', **params})
        authorize()
        return result

    doc = await get('recording/' + recording, {'inc': 'artist-credits+isrcs' if isrc else 'artist-credits'})
    match = _recording(doc, recording, query, meta['duration'], isrc)
    if not match:
        return None
    releases = await _editions(get, recording, query)
    if not releases:
        return None
    ids = list(releases)
    verified = []
    # Bound detailed requests even for large discographies. One proven position
    # can support a unanimous album name, never artwork for unchecked editions.
    for rid in ids[:_MAX_LOOKUPS]:
        document = await get('release/' + rid, {'inc': 'recordings+artist-credits'})
        try:
            ref = release_review.reference(document, rid)
        except (media.MediaError, ValueError, AttributeError, TypeError, OverflowError):
            return None
        album = releases[rid]['title']
        if (normalized(ref['title']) != normalized(album) or ref['status'] != 'Official'
                or query['albumartist'] and normalized(ref['artist']) != normalized(query['albumartist'])):
            return None
        slot = edition_artwork.release_slot(ref, recording, {**meta, 'tags': {**query, 'album': album}})
        if slot:
            verified.append(rid)
            if len(ids) > _MAX_LOOKUPS:
                break
    if not verified:
        return None
    chosen = releases[verified[0]]
    album = chosen['title']
    match['releases'] = list(releases.values())
    release = album_candidates([{'releases': [chosen]}], album)[0]
    covers = []
    if not meta.get('has_art') and verified == ids:
        covers = await _fronts(providers, ids, authorize)
    return {'recording_id': recording, 'release_ids': ids, 'album': album, 'recording': match,
            'release': release, 'covers': covers}
