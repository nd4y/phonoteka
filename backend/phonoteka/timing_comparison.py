"""Describe independent audio anchors without exporting lyrics or inventing timestamps."""
from statistics import median


def summarize(lines):
    details = []
    for number, line in enumerate(lines, 1):
        if not line['text'].strip():
            continue
        reference = line.get('original_ms')
        matched = line.get('start_ms') if line['state'] == 'anchored' else None
        delta = matched - reference if matched is not None and reference is not None else None
        details.append({'line': number, 'reference_ms': reference, 'matched_ms': matched, 'delta_ms': delta,
                        'matched_words': line.get('matched_words', 0), 'words': line.get('words', 0)})
    deltas = [line['delta_ms'] for line in details if line['delta_ms'] is not None]
    offset = median(deltas) if deltas else None
    maximum = max(map(abs, deltas), default=None)
    residual = max((abs(d - offset) for d in deltas), default=None)
    classification = 'no_anchors'
    if deltas:
        if len(deltas) != len(details):
            classification = 'partial'
        elif maximum <= 500:
            classification = 'consistent'
        elif len(deltas) >= 3 and abs(offset) > 500 and residual <= 250:
            classification = 'constant_offset'
        else:
            classification = 'timing_disagreement'
    return {'classification': classification, 'line_details': details, 'lines': len(details),
            'anchored': len(deltas), 'coverage': len(deltas) / max(len(details), 1),
            'median_ms': median(map(abs, deltas)) if deltas else None, 'offset_ms': offset,
            'max_ms': maximum, 'max_residual_ms': residual}


def _recover_window(lines, words, unscored):
    """Use each unambiguous phrase at most once in an independent audio window."""
    from .providers import normalized

    # Index lyrics by prefix. Word boundaries are also checked so a hyphenated
    # ASR word cannot lend part of its time range to another line.
    phrases = {}
    for index, line in enumerate(lines):
        phrase = normalized(line['text']).split()
        if not 3 <= len(phrase) <= 100:
            continue
        node = phrases
        for token in phrase:
            node = node.setdefault(token, {})
        node[None] = (index, len(phrase)) if None not in node else None
    if not phrases:
        return lines

    # Never delete an unreliable word and join the words on either side of it.
    # That can fabricate an exact match or hide a second possible occurrence.
    parts = []
    for position, word in enumerate(words):
        if position and word['start'] < words[position - 1]['end']:
            return lines
        if not unscored or 'probability' in word:
            score = word.get('probability')
            if type(score) not in (float, int) or not .5 <= score <= 1:
                return lines
        if not isinstance(word.get('word'), str):
            return lines
        tokens = normalized(word['word']).split()
        if not tokens:
            return lines
        parts.append(tokens)

    hits = {}
    for first, word in enumerate(words):
        node = phrases
        for last in range(first, len(words)):
            for token in parts[last]:
                node = node.get(token)
                if not node:
                    break
            if not node:
                break
            if None not in node:
                continue
            entry = node[None]
            if entry is None or entry[0] in hits:
                # Multiple lines could claim one occurrence, or vice versa.
                return lines
            index, count = entry
            start, end = word['start'], words[last]['end']
            if end - start > max(15, count * 2) or round(start * 1000) >= round(end * 1000):
                return lines
            hits[index] = (start, end, count)

    output = list(lines)
    previous_end = 0
    for index in sorted(hits):
        start, end, count = hits[index]
        if start < previous_end:
            # Reject both sides of an overlap or a reversal in lyric order.
            return lines
        previous_end = end
        output[index] = {**lines[index], 'state': 'anchored', 'matched_words': count,
                         'start_ms': round(start * 1000), 'end_ms': round(end * 1000), 'recovered': True}
    return output


def recover_unique_lines(lines, words, duration, unscored):
    """Check repeats separately in the gaps between existing independent anchors."""
    from bisect import bisect_left, bisect_right
    from math import isfinite

    if type(duration) not in (float, int) or not isfinite(duration) or duration <= 0:
        return lines
    starts, ends = [], []
    for word in words:
        start, end = word.get('start'), word.get('end')
        if (type(start) not in (float, int) or type(end) not in (float, int)
                or not 0 <= start < end <= duration + .1
                or (starts and (start < starts[-1] or end < ends[-1]))):
            return lines
        starts.append(start)
        ends.append(end)

    # Bounds come only from the original ASR pass. A recovered line must not
    # make a later ambiguous occurrence appear unique by shrinking its window.
    result = list(lines)
    left, lower = 0, 0
    for right in range(len(lines) + 1):
        upper = duration + .1
        if right < len(lines):
            anchor = lines[right]
            if anchor['state'] != 'anchored':
                continue
            start, end = anchor.get('start_ms'), anchor.get('end_ms')
            if (type(start) is not int or type(end) is not int
                    or not lower <= start / 1000 < end / 1000 <= upper):
                return lines
            upper = start / 1000
        if left < right:
            begin, stop = bisect_right(ends, lower), bisect_left(starts, upper)
            if begin < stop and starts[begin] >= lower and ends[stop - 1] <= upper:
                result[left:right] = _recover_window(lines[left:right], words[begin:stop], unscored)
        if right < len(lines):
            left, lower = right + 1, end / 1000
    return result
