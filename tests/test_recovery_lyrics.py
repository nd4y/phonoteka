"""The recovery query is opt-in. Fixtures never send a provider request."""
import asyncio

import pytest

from phonoteka.providers import ProviderError, Providers, matching_timed_lyrics


QUERY = {'title': 'Track', 'artist': 'Singer', 'album': 'Album'}


def row(key, **changes):
    return {'id': key, 'artistName': 'Singer', 'trackName': 'Track', 'albumName': 'Album',
            'duration': 100, 'instrumental': False, 'syncedLyrics': '[00:01]red green blue', **changes}


class Catalogue(Providers):
    def __init__(self, *responses):
        self.calls = []
        self.responses = iter(responses)

    async def get(self, provider, url, params=None):
        assert provider == 'lrclib' and url.startswith('https://lrclib.net/api/')
        self.calls.append((url.split('/api/')[1], params))
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        return result


def test_recovery_gets_every_id_once_and_does_not_stop_after_the_first_lrc():
    provider = Catalogue(row(2), row(5), row(1), [row(2)], [row(3, instrumental=True, syncedLyrics=None)],
                         [row(4, syncedLyrics='[00:04]other text')])
    result = asyncio.run(provider.lyrics(QUERY, 100, recovery_ids=[5, 2, 5]))
    assert provider.calls == [
        ('get/2', None), ('get/5', None),
        ('get', {'track_name': 'Track', 'artist_name': 'Singer', 'album_name': 'Album', 'duration': 100}),
        ('search', {'track_name': 'Track', 'artist_name': 'Singer'}),
        ('search', {'q': 'track singer'}),
        ('search', {'track_name': 'Track', 'artist_name': 'Singer', 'album_name': 'Album'}),
    ]
    assert {r['id'] for r in result} == {f'lrclib:{key}' for key in range(1, 6)}
    assert len(result) == 5 and any(r['instrumental_claim'] for r in result)
    assert all('search_incomplete' not in r and r['timing_verified'] is False for r in result)


def test_standard_lookup_still_stops_on_exact_hit_and_limits_to_eight():
    direct = Catalogue(row(2))
    assert len(asyncio.run(direct.lyrics(QUERY, 100))) == 1
    page = [row(n) for n in range(1, 13)]
    normal = Catalogue(None, page)
    assert len(asyncio.run(normal.lyrics(QUERY, 100))) == 8
    full = Catalogue(None, page, [], [])
    result = asyncio.run(full.lyrics(QUERY, 100, recovery_ids=[]))
    assert len(result) == 12 and all('search_incomplete' not in r for r in result)


def test_alternate_credit_and_duration_are_checked_against_original_file():
    query = {**QUERY, 'title': 'Track (feat. Guest)'}
    rows = [row(1), row(2, artistName='Singer feat. Guest', duration=102.1),
            row(3, artistName='Singer feat. Guest', duration=102),
            row(4, artistName='Singer feat. Guest', trackName='Track (Live)')]
    provider = Catalogue(None, None, [], [], rows, [])
    result = asyncio.run(provider.lyrics(query, 100, recovery_ids=[8]))
    assert ('search', {'track_name': 'Track', 'artist_name': 'Singer'}) in provider.calls
    assert [r['id'] for r in result if matching_timed_lyrics(r)] == ['lrclib:3']


@pytest.mark.parametrize('ids', [[True], [-1], [0], [10**12], ['123'], list(range(1, 34))])
def test_invalid_identifier_list_never_leaves_the_client(ids):
    provider = Catalogue()
    with pytest.raises(ProviderError) as exc:
        asyncio.run(provider.lyrics(QUERY, 100, recovery_ids=ids))
    assert exc.value.code == 'invalid_reference'
    assert not provider.calls


def test_only_unambiguous_recovery_configuration_is_accepted():
    provider = Catalogue()
    with pytest.raises(ValueError):
        asyncio.run(provider.lyrics(QUERY, 100, expanded_only=True, recovery_ids=[]))
    assert not provider.calls


@pytest.mark.parametrize('bad', [row(2), row(1, instrumental=None), row(1, syncedLyrics=['bad']), [row(1)]])
def test_wrong_id_or_invalid_shape_is_not_counted_as_evidence(bad):
    provider = Catalogue(bad, row(3), [], [], [])
    result = asyncio.run(provider.lyrics(QUERY, 100, recovery_ids=[1]))
    assert len(result) == 1 and result[0]['id'] == 'lrclib:3'
    assert result[0]['search_incomplete'] == 'invalid_response'


def test_missing_original_id_is_not_a_silent_replacement():
    provider = Catalogue(row(5), None, [], [], [])
    with pytest.raises(ProviderError) as exc:
        asyncio.run(provider.lyrics(QUERY, 100, recovery_ids=[7]))
    assert exc.value.code == 'invalid_response'


def test_changed_content_under_same_id_marks_entire_set_incomplete():
    provider = Catalogue(row(1), None, [row(1, syncedLyrics='[00:02]other timing'), row(2)], [], [])
    result = asyncio.run(provider.lyrics(QUERY, 100, recovery_ids=[1]))
    assert len(result) == 2 and all(r['search_incomplete'] == 'reference_changed' for r in result)


def test_later_full_page_cannot_hide_a_reference_conflict():
    provider = Catalogue(row(1), None, [row(1, syncedLyrics='[00:02]other timing')],
                         [row(n + 2) for n in range(20)], [])
    result = asyncio.run(provider.lyrics(QUERY, 100, recovery_ids=[1]))
    assert result and all(r['search_incomplete'] == 'reference_changed' for r in result)


@pytest.mark.parametrize('count', [20, 21])
def test_possible_or_definite_page_truncation_preserves_a_warning(count):
    provider = Catalogue(None, [row(n + 1) for n in range(count)], [], [])
    result = asyncio.run(provider.lyrics(QUERY, 100, recovery_ids=[]))
    assert len(result) == 20 and all(r['search_incomplete'] == 'search_truncated' for r in result)


def test_distinct_candidate_limit_is_explicit_across_pages():
    provider = Catalogue(None, [row(n) for n in range(1, 19)], [row(n) for n in range(19, 36)], [])
    result = asyncio.run(provider.lyrics(QUERY, 100, recovery_ids=[]))
    assert len(result) == 32 and all(r['search_incomplete'] == 'search_truncated' for r in result)


@pytest.mark.parametrize('code', ['rate_limited', 'provider_cooldown', 'provider_policy_denied'])
def test_pause_and_permissions_propagate_even_after_an_exact_match(code):
    provider = Catalogue(row(1), ProviderError(code, 'lrclib', 'stop'))
    with pytest.raises(ProviderError) as exc:
        asyncio.run(provider.lyrics(QUERY, 100, recovery_ids=[]))
    assert exc.value.code == code and len(provider.calls) == 2


def test_partial_network_response_is_not_a_complete_search():
    provider = Catalogue(row(1), ProviderError('provider_unavailable', 'lrclib', 'offline'))
    result = asyncio.run(provider.lyrics(QUERY, 100, recovery_ids=[]))
    assert len(result) == 1 and result[0]['search_incomplete'] == 'provider_unavailable'
    assert len(provider.calls) == 2
