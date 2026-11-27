"""Deliver the source documents of records: their other parts, and a linked amendment.

A long document, such as a past conversation, enters the store as several records of one
source. A lookup that finds one part then delivers the other parts too, in part order.

A later document that amends a decision repeats many rare words of the first one. The link
rule ranks the other sources with BM25, with the text of the delivered source as the query.
It links the best source only when its score is well above the score of the next one.
"""

import math
import re
from collections import Counter

# The largest delivery, in the bytes of the delivered records, when a record has a source.
# The memory-harness prototypes E1 and E2 of 26 November 2026 used this budget.
SOURCE_DELIVERY_BYTES = 8192
# BM25 constants, the defaults of SQLite FTS5.
BM25_K1 = 1.2
BM25_B = 0.75
# The best score must be at least this many times the second score.
# In the sde-bench screen of 26 November 2026, the 6 amendments had a ratio from 2.77 to
# 6.65, and the best sources of the other 55 tasks had at most 1.37.
LINK_MARGIN = 1.5
# The store keeps a source name of at most this many characters.
SOURCE_MAX_CHARS = 200
# The link needs at least this many other sources, so that a second score exists.
LINK_MIN_OTHERS = 2
WORD = re.compile(r"[a-z0-9_]+")
LINK_STOP_WORDS = frozenset(
    "the a an and or of to in on for is it that this we i you be with as at by from are "
    "was so if not but do does then than they them our ours its it's what which when there "
    "here yes no just one two all any can will would should could right ok also".split()
)


def check_source(source: str | None, part: int | None) -> None:
    """Refuse a source without a part, a part without a source, or an invalid value."""
    if source is None and part is None:
        return
    valid = (
        source is not None
        and bool(source.strip())
        and len(source) <= SOURCE_MAX_CHARS
        and isinstance(part, int)
        and not isinstance(part, bool)
        and part >= 0
    )
    if not valid:
        raise ValueError(
            f"Give a source of at most {SOURCE_MAX_CHARS} characters with a part of 0 or more."
        )


def link_words(text: str) -> list[str]:
    return [
        word
        for word in WORD.findall(text.lower())
        if word not in LINK_STOP_WORDS and len(word) > 1
    ]


def bm25_scores(query: list[str], documents: dict[str, list[str]]) -> dict[str, float]:
    """Score each document for the query terms. Each query term counts once."""
    counts = {name: Counter(terms) for name, terms in documents.items()}
    lengths = {name: len(terms) for name, terms in documents.items()}
    average = sum(lengths.values()) / len(documents)
    frequency = Counter(word for count in counts.values() for word in count)
    total = len(documents)

    scores: dict[str, float] = {}
    for name, count in counts.items():
        score = 0.0
        for word in set(query):
            seen = count.get(word, 0)
            if not seen:
                continue
            rarity = math.log(
                1 + (total - frequency[word] + 0.5) / (frequency[word] + 0.5)
            )
            norm = seen + BM25_K1 * (1 - BM25_B + BM25_B * lengths[name] / average)
            score += rarity * seen * (BM25_K1 + 1) / norm
        scores[name] = score
    return scores


def linked_source(delivered: str, texts: dict[str, str]) -> str | None:
    """Return the source that the delivered source links to, or None.

    `texts` holds the full text of every source, the delivered one included.
    """
    others = {
        name: link_words(text) for name, text in texts.items() if name != delivered
    }
    if delivered not in texts or len(others) < LINK_MIN_OTHERS:
        return None

    scores = bm25_scores(link_words(texts[delivered]), others)
    (best, first), (_, second) = sorted(
        scores.items(), key=lambda item: item[1], reverse=True
    )[:2]
    if first <= 0 or first < LINK_MARGIN * second:
        return None
    return best
