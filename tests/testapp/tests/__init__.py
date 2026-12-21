import warnings
from contextlib import contextmanager
from functools import wraps


@contextmanager
def ignore_concurrent_transition_deprecation():
    """Limit the expected warning to the legacy test model declarations."""
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"^ConcurrentTransitionMixin is deprecated\.",
            category=DeprecationWarning,
        )
        yield


def passthrough(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        return fn(*args, **kwargs)

    return wrapped
