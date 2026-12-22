"""Local BM25 over an already authorized projection. No language or intent rules."""
from collections import Counter
from math import log1p
from unicodedata import normalize

from ..recall import _rrf_merge


def tokens(text):
    """Keep whole words and decimals. Use overlapping pairs for unsegmented Han runs."""
    text = normalize("NFKC", text).casefold()
    i = 0
    while i < len(text):
        start = i
        c = text[i]
        i += 1
        if _han(c):
            while i < len(text) and _han(text[i]):
                i += 1
            if i == start + 1:
                yield c
            else:
                for pos in range(start, i - 1):
                    yield text[pos:pos + 2]
        elif c.isdecimal():
            while i < len(text) and text[i].isdecimal():
                i += 1
            if i + 1 < len(text) and text[i] == "." and text[i + 1].isdecimal():
                i += 1
                while i < len(text) and text[i].isdecimal():
                    i += 1
            yield text[start:i]
        elif c.isalpha():
            while i < len(text) and text[i].isalnum() and not _han(text[i]):
                i += 1
            yield text[start:i]


def _han(c):
    return "\u3400" <= c <= "\u9fff" or "\U00020000" <= c <= "\U000323af"


def bm25(documents, query):
    """Return positive hits only. Smoothed IDF also works for one-record profiles."""
    wanted = set(tokens(query))
    if not wanted:
        return []
    matches = []
    df = Counter()
    count = total = 0
    for key, text in documents:
        words = list(tokens(text))
        total += len(words)
        count += 1
        freq = Counter(t for t in words if t in wanted)
        if freq:
            df.update(freq.keys())
            matches.append((key, len(words), freq))
    if not matches:
        return []
    mean = total / count
    idf = {t: log1p((count - n + .5) / (n + .5)) for t, n in df.items()}

    def score(hit):
        _, size, freq = hit
        norm = 1.5 * (.25 + .75 * size / mean)
        return sum(idf[t] * n * 2.5 / (n + norm) for t, n in freq.items())

    return [key for key, _, _ in sorted(matches, key=score, reverse=True)]


def fact_hits(facts, query):
    return bm25(((f.id, " ".join((f.content, f.timeline.get("activity") or "", f.event_date or "")))
                 for f in facts), query)


def topic_hits(entries, query, semantic):
    entries = {item["id"]: item for item in entries}
    def documents():
        for key, item in entries.items():
            yield key, " ".join([item["name"], *item.get("aliases", ()), item.get("scope") or "",
                                 item.get("summary") or ""])
    return _rrf_merge(bm25(documents(), query), list(dict.fromkeys(k for k in semantic if k in entries)))
