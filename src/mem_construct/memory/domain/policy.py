"""Select a retrieval action from verified outcomes."""

import math
from collections.abc import Mapping, Sequence
from typing import Any


# A rank key holds the matched reference count and the score of a ranked record.
RankKey = tuple[int, float]


def within_margin(keys: Sequence[RankKey], margin: float) -> list[int]:
    """Return the positions of the records that the first lookup keeps.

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


def ucb_action(known: Mapping[str, Mapping[str, Any]], available: Sequence[str]) -> str:
    """Select like the MemCon paper: UCB over the mean reward with an efficiency bonus.

    known maps each action to its verified outcomes: n, rate, and the mean cost or None.
    """
    # MemCon rewards success with +1 and failure with -0.5. It adds 0.3 * (1 - T / T_max).
    # Here T is the mean uncached input, and T_max is the largest mean among compared actions.
    costs = [r["cost"] for r in known.values() if r["cost"] is not None]
    ceiling = max(costs) if costs and len(costs) == len(known) else None
    total = sum(r["n"] for r in known.values())

    def score(action: str) -> float:
        row = known.get(action)
        if row is None:
            return math.inf
        value = 1.5 * row["rate"] - 0.5
        if ceiling:
            value += 0.3 * max(0.0, 1 - row["cost"] / ceiling)
        return value + 1.4 * math.sqrt(math.log(total) / row["n"])

    return max(available, key=score)
