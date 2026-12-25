"""Keep a failure that repeats, during an outage, from flooding the log.

A failure of one kind is logged at ``WARNING`` at most once per interval; the
ones in between go to ``DEBUG`` and are counted into the next warning. During
an outage every request failed and logged, which turned a cache outage into a
log flood (#583, #659).
"""

import logging
import time

_FAILURE_LOG_INTERVAL = 60.0
# (what, route) -> (when it was last logged at WARNING, failures since then).
# Both parts come from the code, a message and a route's template, never from
# a requested path, a cache key or a lock name, so this stays small.
_failure_log: dict[tuple[str, str | None], tuple[float, int]] = {}


def failures_to_report(what: str, route: str | None = None) -> int | None:
    """How many failures went unlogged since the last warning about ``what``.

    None if that warning is less than an interval old: this failure is then
    counted, and belongs at ``DEBUG``.
    """
    now = time.monotonic()
    last = _failure_log.get((what, route))
    if last is not None and now - last[0] < _FAILURE_LOG_INTERVAL:
        _failure_log[what, route] = (last[0], last[1] + 1)
        return None
    _failure_log[what, route] = (now, 0)
    return 0 if last is None else last[1]


def more_text(count: int) -> str:
    """The end of a warning: the ``count`` failures it also stands for."""
    return f" ({count} more since the last warning, at DEBUG)" if count else ""


def warn_throttled(
    logger: logging.Logger,
    message: str,
    *args: object,
    route: str | None = None,
    exc_info: BaseException | None = None,
) -> None:
    """``logger.warning(message, *args)``, or ``DEBUG`` if it was just logged.

    ``message`` tells the kinds of failure apart, so it must be a constant.
    ``route`` is a route's path template, for a failure of one route's handler
    that another route's must not hide. A warning that counts earlier failures
    leaves the traceback out: the first one had it.
    """
    count = failures_to_report(message, route)
    if count is None:
        logger.debug(message, *args, exc_info=exc_info, stacklevel=2)
        return
    message += "%s"
    logger.warning(
        message,
        *args,
        more_text(count),
        exc_info=None if count else exc_info,
        stacklevel=2,
    )
