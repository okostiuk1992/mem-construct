"""Select the records that a lookup keeps."""

from collections.abc import Sequence


# A rank key holds the matched reference count and the score of a ranked record.
RankKey = tuple[int, float]


def within_margin(keys: Sequence[RankKey], margin: float) -> list[int]:
    """Return the positions of the records that a lookup keeps.

    The first record stays. A later record stays when it matches at least as many
    references as the first record, and its score times margin reaches the first score.
    """
    if not keys:
        return []
    first_refs, first_score = keys[0]
    return [0] + [
        index
        for index, (refs, score) in enumerate(keys[1:], 1)
        if refs >= first_refs and first_score <= margin * score
    ]
