"""Keep a failure that repeats, during an outage, from flooding the log.

A failure of one kind is logged at ``WARNING`` at most once per interval; the
ones in between go to ``DEBUG`` and are counted into the next warning. During
an outage every request failed and logged, which turned a cache outage into a
log flood (#583, #659).
"""

import logging
import time
from collections.abc import Hashable

_FAILURE_LOG_INTERVAL = 60.0
# (what, source) -> (when it was last logged at WARNING, failures since then).
# Both parts come from the code, never from a requested path, a cache key or a
# lock name, so this stays small.
_failure_log: dict[tuple[str, Hashable], tuple[float, int]] = {}


def failures_to_report(what: str, source: Hashable = None) -> int | None:
    """How many failures went unlogged since the last warning about ``what``.

    None if that warning is less than an interval old: this failure is then
    counted, and belongs at ``DEBUG``.
    """
    now = time.monotonic()
    last = _failure_log.get((what, source))
    if last is not None and now - last[0] < _FAILURE_LOG_INTERVAL:
        _failure_log[what, source] = (last[0], last[1] + 1)
        return None
    _failure_log[what, source] = (now, 0)
    return 0 if last is None else last[1]


def kind_of(error: BaseException) -> str:
    """An exception's type, as a ``source``: with its module, as names repeat."""
    return f"{type(error).__module__}.{type(error).__qualname__}"


def more_text(count: int) -> str:
    """The end of a warning: the ``count`` failures it also stands for."""
    return f" ({count} more since the last warning, at DEBUG)" if count else ""


def warn_throttled(
    logger: logging.Logger,
    message: str,
    *args: object,
    source: Hashable = None,
    exc_info: BaseException | None = None,
) -> None:
    """``logger.warning(message, *args)``, or ``DEBUG`` if it was just logged.

    ``message`` tells the kinds of failure apart, so it must be a constant.
    ``source`` is what failed, when a failure of one must not hide another's: a
    decorated handler and its path template, say.
    """
    count = failures_to_report(message, source)
    if count is None:
        logger.debug(message, *args, exc_info=exc_info, stacklevel=2)
        return
    message += "%s"
    logger.warning(
        message,
        *args,
        more_text(count),
        exc_info=exc_info,
        stacklevel=2,
    )
