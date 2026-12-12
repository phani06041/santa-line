"""Secret Santa draw: a random derangement (nobody gets themself).

We use a single random cycle (Sattolo's algorithm): shuffle the members and
each person gives to the next one, the last gives to the first. That is always
a valid derangement, never fails, and avoids two people simply swapping gifts
(for groups of 3+), which makes guessing your Santa harder.
"""
import secrets


def draw_cycle(member_ids, rng=None):
    """Return {giver_id: receiver_id}. Needs at least 2 members."""
    ids = list(member_ids)
    if len(ids) < 2:
        raise ValueError("need at least 2 members")
    rng = rng or secrets.SystemRandom()
    rng.shuffle(ids)
    return {ids[i]: ids[(i + 1) % len(ids)] for i in range(len(ids))}
