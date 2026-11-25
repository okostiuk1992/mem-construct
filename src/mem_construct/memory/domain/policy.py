"""Select a retrieval action from verified outcomes."""

import math
from collections.abc import Mapping, Sequence
from typing import Any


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
