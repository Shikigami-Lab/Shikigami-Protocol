"""Local BM25 over an already authorized projection."""
from collections import Counter
from math import log1p
from unicodedata import normalize

from ..recall import _rrf_merge


# Apply identically to query and documents, before document length and DF.
# Avoid modals, quantifiers, negation and temporal terms (including May).
# Leave ambiguous US/IT searchable even after case folding.
_EN_STOP = frozenset("""
    a an the and or of to for with
    is am are was were be been being
    i you he she we they me him her them
    my your his its our their this that these those
""".split())

# Do not strip individual characters inside words (目的地, 了解, 和田).
# Split *before* forming pairs so neither edges nor joined fragments vote.
_HAN_STANDALONE = frozenset("的了是和与吗呢啊吧我你他她它")
_HAN_BREAK = tuple(
    form for pronoun in "我你他她它" for form in (pronoun + "们的", pronoun + "们", pronoun + "的")
) + ("这个", "那个", "这些", "那些", "以及", "请问", "什么")


def _han_parts(run):
    start = pos = 0
    while pos < len(run):
        if not run.startswith(_HAN_BREAK, pos):
            pos += 1
            continue
        yield run[start:pos]
        pos += next(len(word) for word in _HAN_BREAK if run.startswith(word, pos))
        start = pos
    yield run[start:].removesuffix("吗")


def _han_tokens(run):
    for part in _han_parts(run):
        if not part or part in _HAN_STANDALONE:
            continue
        if len(part) == 1:
            yield part
        else:
            for pos in range(len(part) - 1):
                yield part[pos:pos + 2]


def _identifier_part(text, start, end):
    # Keep components of hyphenated/underscored codes in either order.
    return ((start >= 2 and text[start - 1] in "-_" and text[start - 2].isalnum())
            or (end + 1 < len(text) and text[end] in "-_" and text[end + 1].isalnum()))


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
            yield from _han_tokens(text[start:i])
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
            word = text[start:i]
            if word not in _EN_STOP or _identifier_part(text, start, i):
                yield word


def _han(c):
    return "\u3400" <= c <= "\u9fff" or "\U00020000" <= c <= "\U000323af"


def bm25(documents, query):
    return [key for key, _ in scored_hits(documents, query)]


def scored_hits(documents, query):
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

    return sorted(((hit[0], score(hit)) for hit in matches), key=lambda pair: pair[1], reverse=True)


def fact_hits(facts, query):
    return bm25(((f.id, " ".join((f.content, f.timeline.get("activity") or "", f.event_date or "")))
                 for f in facts), query)


def topic_hits(entries, query, semantic, *, matched=None):
    entries = {item["id"]: item for item in entries}
    def documents():
        for key, item in entries.items():
            yield key, " ".join([item["name"], *item.get("aliases", ()), item.get("scope") or "",
                                 item.get("summary") or ""])
    ranked = bm25(documents(), query)
    if matched is not None:
        matched.update(ranked)
    return _rrf_merge(ranked, list(dict.fromkeys(k for k in semantic if k in entries)))
