"""Was the previous completed session sideways in a run that began right after a bull session? (KR/US)

Pure functions over per-session market regime labels. Each label is the production regime computed
on closes up to and including that session (the per-market builders live next to the regime code:
``cores/data_prefetch.py`` KR, ``prism-us/cores/data_prefetch.py`` US). ``None`` means unknown and
is never read as "not from bull": the buy gate records it and does not block.
"""
BULL = {"strong_bull", "moderate_bull"}
# Sessions inspected newest-first; a sideways run that has not started within it stays unknown.
LOOKBACK_SESSIONS = 250


def walk_back_labels(label_at, count, lookback=LOOKBACK_SESSIONS):
    """Chronological labels of the newest sessions, computed newest-first until the sideways run ends.

    ``label_at(i)`` is the label of session ``i`` (0 = oldest of ``count``), ``None`` when unknown.
    """
    labels = []
    for i in range(count - 1, max(count - 1 - lookback, -1), -1):
        labels.append(label_at(i))
        if labels[-1] != "sideways":
            break
    return labels[::-1]


def sideways_from_bull(labels):
    """True/False for the last label; None when it or the label before its sideways run is unknown."""
    if not labels or labels[-1] is None:
        return None
    if labels[-1] != "sideways":
        return False
    for label in reversed(labels[:-1]):
        if label != "sideways":
            return None if label is None else label in BULL
    return None
