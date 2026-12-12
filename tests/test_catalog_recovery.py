"""Bounded catalogue refresh against synthetic returned provider data only."""
import asyncio
import base64
from copy import deepcopy
from types import SimpleNamespace

import pytest

from phonoteka import catalog_recovery, media
from phonoteka.providers import ProviderError

RID = '00000000-0000-4000-8000-000000000001'
ISRC = 'GBABC2400001'
ARTIST = [{'name': 'Example Quartet'}]
TAGS = {'artist': 'Example Quartet', 'title': 'First Movement', 'tracknumber': '1/1', 'discnumber': '1'}
ED = '11111111-1111-4111-8111-111111111111'


def release(n):
    return {'id': ED[:-3] + f'{n:03d}', 'status': 'Official', 'title': 'Example Album',
            'artist-credit': ARTIST, 'release-group': {'secondary-types': []}, 'date': '2020'}


class Catalogue:
    settings = SimpleNamespace(musicbrainz_host='mb.invalid')

    def __init__(self, count=1):
        self.recording = {'id': RID, 'isrcs': [ISRC], 'title': TAGS['title'],
                          'length': 75000, 'artist-credit': ARTIST}
        self.entries = [release(n) for n in range(count)]
        self.ids = [r['id'] for r in self.entries]
        self.releases = {}
        for row in self.entries:
            slot = {'position': 1, 'id': row['id'], 'recording': self.recording}
            self.releases[row['id']] = {**row, 'media': [{'position': 1, 'track-count': 1, 'tracks': [slot]}]}
        self.actions = []
        self.fronts = dict.fromkeys(self.ids, b'same bytes from validated CAA adapter')
        self.page_limit = 100
        self.page_overrides = {}

    async def get(self, provider, url, params):
        assert provider == 'musicbrainz' and params['fmt'] == 'json'
        assert url.startswith('https://mb.invalid/ws/2/')
        path = url.split('/ws/2/')[1]
        self.actions.append(path)
        if path == 'recording/' + RID:
            return self.recording
        if path == 'release':
            assert params['recording'] == RID and 'release-groups' in params['inc']
            offset = params['offset']
            return {'release-count': len(self.entries), 'release-offset': offset,
                    'releases': self.entries[offset:offset + self.page_limit],
                    **self.page_overrides.get(offset, {})}
        return self.releases[path.removeprefix('release/')]

    async def cover(self, rid):
        self.actions.append('cover/' + rid)
        image = self.fronts[rid]
        if isinstance(image, Exception):
            raise image
        if image is None:
            return None
        return {'id': 'caa:' + rid, 'kind': 'cover', 'provider': 'coverartarchive', 'release_id': rid,
                'cover': 'data:image/png;base64,' + base64.b64encode(image).decode()}


def run(catalogue, tags=TAGS, *, authorize=lambda: None, **kwargs):
    meta = {'tags': deepcopy(tags), 'duration': 75, 'has_art': False}
    result = asyncio.run(catalog_recovery.discover(catalogue, RID, meta, authorize, **kwargs))
    assert meta['tags'] == tags
    return result


def test_exact_recording_isrc_full_release_and_native_candidates():
    catalog = Catalogue()
    catalog.recording['length'] = 77000
    out = run(catalog, isrc=ISRC)
    assert out['recording_id'] == RID
    assert out['recording']['identification'] == 'recording_id_lookup'
    assert out['recording']['match']['state'] == 'matching_metadata'
    assert out['recording']['duration'] == 77
    assert out['album'] == 'Example Album'
    assert out['release_ids'] == catalog.ids
    assert out['release']['tags'] == {'album': out['album'], 'date': '2020', 'musicbrainz_albumid': catalog.ids[0]}
    assert out['release']['id'] == 'mb-release:' + catalog.ids[0]
    assert [r['id'] for r in out['recording']['releases']] == catalog.ids
    assert [c['release_id'] for c in out['covers']] == catalog.ids


@pytest.mark.parametrize('bad', [{'title': 'Remix'}, {'artist-credit': [{'name': 'Another Quartet'}]},
                                 {'id': ED}, {'length': 77001}, {'length': None}, {'isrcs': ['USABC2400001']},
                                 {'isrcs': None}, {'artist-credit': [None]}])
def test_reject_mismatched_recording_before_release_requests(bad):
    catalog = Catalogue()
    catalog.recording.update(bad)
    assert run(catalog, isrc=ISRC) is None
    assert catalog.actions == ['recording/' + RID]


@pytest.mark.parametrize('bad', [{'title': ''}, {'artist': ['A', 'B']}, {'album': ['One', 'Two']},
                                 {'musicbrainz_trackid': ED}, {'musicbrainz_albumid': 'invalid'},
                                 {'tracknumber': 'not-a-number'}])
def test_invalid_embedded_identity_never_makes_request(bad):
    catalog = Catalogue()
    assert run(catalog, {**TAGS, **bad}) is None
    assert not catalog.actions


def test_missing_album_rejects_unmarked_and_compilation_only_editions():
    for group in (None, {}, {'secondary-types': ['Compilation']}):
        catalog = Catalogue()
        catalog.entries[0]['release-group'] = group
        assert run(catalog) is None
    catalog = Catalogue()
    catalog.entries[0]['artist-credit'] = [{'name': 'Various Artists'}]
    assert run(catalog) is None


def test_missing_album_never_uses_first_page_as_proof_and_existing_album_filters():
    catalog = Catalogue(2)
    catalog.page_limit = 1
    catalog.entries[1]['title'] = 'Second Album'
    assert run(catalog) is None
    assert catalog.actions.count('release') == 2
    assert not any(a.startswith('cover/') for a in catalog.actions)
    result = run(catalog, {**TAGS, 'album': 'Example Album'})
    assert result['release_ids'] == [catalog.ids[0]]
    assert run(catalog, {**TAGS, 'album': 'Example Album', 'musicbrainz_albumid': catalog.ids[1]}) is None


@pytest.mark.parametrize('bad', [{'release-count': 5}, {'release-offset': 0}, {'releases': []},
                                 {'releases': [release(0)]}, {'releases': [None]}])
def test_incomplete_duplicate_or_inconsistent_browse_rejected(bad):
    catalog = Catalogue(2)
    catalog.page_limit = 1
    catalog.page_overrides[1] = bad
    assert run(catalog) is None
    assert not any(a.startswith('release/') for a in catalog.actions)


def test_unanimous_artwork_requires_every_matching_edition_and_every_slot():
    catalog = Catalogue(3)
    result = run(catalog)
    assert [c['release_id'] for c in result['covers']] == catalog.ids
    catalog.releases[catalog.ids[-1]]['media'][0]['tracks'][0]['position'] = 2
    result = run(catalog)
    assert result['album'] == 'Example Album' and result['covers'] == []
    assert run(catalog, {**TAGS, 'discnumber': 2}) is None
    assert run(catalog, {**TAGS, 'musicbrainz_releasetrackid': ED}) is None


@pytest.mark.parametrize('front', [b'different cover', None, media.MediaError('invalid_cover', 'invalid')])
def test_disputed_or_missing_front_keeps_only_agreed_album(front):
    catalog = Catalogue(2)
    catalog.fronts[catalog.ids[1]] = front
    result = run(catalog)
    assert result['album'] == 'Example Album' and result['covers'] == []


def test_large_release_list_not_truncated_and_no_unchecked_edition_artwork():
    catalog = Catalogue(17)
    result = run(catalog)
    assert result['release_ids'] == catalog.ids
    assert len(result['recording']['releases']) == 17
    assert result['covers'] == []
    assert len([x for x in catalog.actions if x.startswith('release/')]) == 1
    assert not any(x.startswith('cover/') for x in catalog.actions)


def test_incomplete_reference_or_wrong_track_rejected():
    catalog = Catalogue()
    disc = catalog.releases[catalog.ids[0]]['media'][0]
    disc['track-count'] = 2
    assert run(catalog) is None
    disc['track-count'] = 1
    disc['tracks'][0]['recording'] = {**catalog.recording, 'id': ED}
    assert run(catalog) is None


def test_authorization_and_provider_errors_propagate():
    catalog = Catalogue()

    def authorize():
        if 'release' in catalog.actions:
            raise media.MediaError('cancelled', 'cancelled')

    with pytest.raises(media.MediaError, match='cancelled'):
        run(catalog, authorize=authorize)
    assert catalog.actions == ['recording/' + RID, 'release']
    catalog.fronts[catalog.ids[0]] = ProviderError('rate_limited', 'coverartarchive', 'cooldown')
    with pytest.raises(ProviderError):
        run(catalog)
