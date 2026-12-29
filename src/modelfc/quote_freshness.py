"""One default for live and replayed quote comparisons across competitions."""
from datetime import timedelta

MAX_AGE_SECONDS = 300
MAX_AGE = timedelta(seconds=MAX_AGE_SECONDS)


def fresh(retrieved, evaluated):
    """Use the original retrieval and evaluation clocks, never the replay wall time."""
    return timedelta(0) <= evaluated - retrieved <= MAX_AGE


def valid_change(changed, retrieved):
    """A change is provenance, not a heartbeat. Never admit a future price."""
    return changed <= retrieved
