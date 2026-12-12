"""Recovery uses independent word times. None of these diagnostics accept lyrics."""
from copy import deepcopy

import pytest

from phonoteka.timing_comparison import recover_unique_lines, summarize


def missing(text='one two three', at=4000):
    return {'state': 'unaligned', 'text': text, 'original_ms': at, 'start_ms': None, 'end_ms': None,
            'words': len(text.split()), 'matched_words': 0}


def anchor(start, end):
    return {'state': 'anchored', 'text': 'fixed words', 'original_ms': 0,
            'start_ms': start * 1000, 'end_ms': end * 1000, 'words': 2, 'matched_words': 2}


def spoken(text, start):
    return [{'word': token, 'start': start + index, 'end': start + index + .6, 'probability': .9}
            for index, token in enumerate(text.split())]


def test_repeated_occurrences_use_original_independent_windows_only():
    lines = [anchor(0, 2), missing(at=12000), anchor(7, 9), missing(at=3000), anchor(16, 18)]
    words = (spoken('fixed words', 0) + spoken('one two three', 3) + spoken('fixed words', 7)
             + spoken('one two three', 12) + spoken('fixed words', 16))
    original = deepcopy(lines)
    updated = recover_unique_lines(lines, words, 20, False)
    assert lines == original
    assert [x['start_ms'] for x in updated] == [0, 3000, 7000, 12000, 16000]
    assert [x['end_ms'] for x in updated if x.get('recovered')] == [5600, 14600]
    assert all(x['matched_words'] == x['words'] == 3 for x in updated if x.get('recovered'))
    assert updated[1]['original_ms'] == 12000 and updated[3]['original_ms'] == 3000
    assert summarize(updated)['classification'] == 'timing_disagreement'


def test_an_ambiguous_window_cannot_invalidate_a_separate_unambiguous_occurrence():
    lines = [missing(), anchor(8, 10), missing()]
    words = spoken('one two three', 0) + spoken('one two three', 4) + spoken('one two three', 12)
    updated = recover_unique_lines(lines, words, 20, False)
    assert updated[0] == lines[0]
    assert updated[2]['recovered'] and updated[2]['start_ms'] == 12000


def test_one_occurrence_cannot_fill_both_sides_of_a_separator():
    lines = [missing(), anchor(6, 8), missing()]
    updated = recover_unique_lines(lines, spoken('one two three', 1), 20, False)
    assert updated[0]['start_ms'] == 1000 and updated[2] == lines[2]


@pytest.mark.parametrize('texts,audio', [
    (['one two three'] * 2, 'one two three'),
    (['one two three'] * 2, 'one two three one two three'),
    (['one two three'], 'one two three one two three'),
    (['one two three', 'two three four'], 'one two three four'),
    (['one two three', 'four five six'], 'four five six one two three'),
    (['one two three', 'four five six'], 'four five six one two three four five six'),
    (['one two'], 'one two'),
    (['one two three'], 'other-one two three'),
])
def test_rejects_ambiguous_overlapping_reversed_or_incomplete_words(texts, audio):
    lines = [missing(text) for text in texts]
    assert recover_unique_lines(lines, spoken(audio, 0), 20, False) == lines


@pytest.mark.parametrize('probability', [.49, 1.5, False, None, float('nan')])
@pytest.mark.parametrize('unscored', [True, False])
def test_unreliable_word_cannot_be_skipped_to_manufacture_an_exact_phrase(probability, unscored):
    words = spoken('one missing two three', 0)
    words[1]['probability'] = probability
    assert recover_unique_lines([missing()], words, 20, unscored) == [missing()]


def test_unscored_words_require_an_explicit_engine_contract():
    words = spoken('один два три', 2)
    for word in words:
        del word['probability']
    lines = [missing('Один, два - три!')]
    assert recover_unique_lines(lines, words, 20, False) == lines
    assert recover_unique_lines(lines, words, 20, True)[0]['start_ms'] == 2000


@pytest.mark.parametrize('change', [
    {'start': .5}, {'start': 1.7}, {'start': -1}, {'end': 40}, {'start': float('nan')}, {'end': None},
])
def test_rejects_bad_timeline_or_overlapping_words(change):
    words = spoken('one two three', 0)
    words[1].update(change)
    assert recover_unique_lines([missing()], words, 20, False) == [missing()]


def test_rejects_crossing_anchor_and_excessive_span():
    lines = [missing(), anchor(3, 5)]
    assert recover_unique_lines(lines, spoken('one two three', 1), 20, False) == lines
    long = spoken('one two three', 0)
    long[2].update(start=17, end=18)
    assert recover_unique_lines([missing()], long, 20, False) == [missing()]
