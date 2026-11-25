"""Select a retrieval action from verified outcomes."""

import math


def ucb_action(known, available):
    """Select like the MemCon paper: UCB over the mean reward with an efficiency bonus."""
    # MemCon rewards success with +1 and failure with -0.5. It adds 0.3 * (1 - T / T_max).
    # Here T is the mean uncached input, and T_max is the largest mean among compared actions.
    costs = [r["cost"] for r in known.values() if r["cost"] is not None]
    ceiling = max(costs) if costs and len(costs) == len(known) else None
    total = sum(r["n"] for r in known.values())

    def score(action):
        row = known.get(action)
        if row is None:
            return math.inf
        value = 1.5 * row["rate"] - 0.5
        if ceiling:
            value += 0.3 * max(0.0, 1 - row["cost"] / ceiling)
        return value + 1.4 * math.sqrt(math.log(total) / row["n"])

    return max(available, key=score)
