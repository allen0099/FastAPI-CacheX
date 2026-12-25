"""Type definitions and type aliases for FastAPI-CacheX."""

import hmac
import logging
import re
import secrets
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass

from fastapi import Request

from fastapi_cachex.exceptions import CacheXError

logger = logging.getLogger(__name__)

# Separates the components of an HTTP cache key. Every client-controlled
# component is percent-encoded first (see ``escape_key_component``), so a
# single ``|`` is enough; the query string is URL-encoded and never has one.
CACHE_KEY_SEPARATOR = "|"

# First component of every HTTP cache key (see ``CacheKey``). 0.3.x keys had no
# tag and used ``|||``; ``http:v2`` (0.4.0 to 0.6.x) had no scheme (#576). The
# next format change bumps it.
HTTP_KEY_FORMAT_TAG = "http:v3"

# Type for custom cache key builder function
CacheKeyBuilder = Callable[[Request], str]

_KEY_ESCAPES = {"%": "%25", "|": "%7C"}
_KEY_UNESCAPES = {escaped: char for char, escaped in _KEY_ESCAPES.items()}
_KEY_UNESCAPE_RE = re.compile("%25|%7C")


def escape_key_component(value: str) -> str:
    """Percent-encode ``|`` and ``%`` so ``value`` cannot contain the separator.

    The host header and the decoded URL path are client-controlled and may
    contain ``|``; left as is, one request's components could line up into
    another request's key. Encoding ``%`` as well keeps the mapping reversible,
    so two different values never share an encoding.
    """
    return value.replace("%", "%25").replace("|", "%7C")


def unescape_key_component(value: str) -> str:
    """Reverse ``escape_key_component``."""
    return _KEY_UNESCAPE_RE.sub(lambda match: _KEY_UNESCAPES[match.group()], value)


def error_text(error: BaseException) -> str:
    """``str(error)`` for a log line, or a placeholder if that raises.

    Logged with ``%r``, so the text is built before the call: an exception
    whose ``__str__`` raises must not replace the response being served.
    """
    try:
        return str(error)
    except Exception:  # noqa: BLE001 - anything a custom __str__ may raise
        return f"<unprintable {type(error).__name__}>"


# Made once per process, so a reference cannot be tested against guessed keys
# (#638). Workers forked after this import share it, which is harmless.
_LOG_REF_KEY = secrets.token_bytes(32)


def log_ref(value: str) -> str:
    """Return a short digest that identifies ``value`` in logs without revealing it.

    Cache keys carry the raw query string, ``vary`` header values and custom
    key components; logging them at ``WARNING`` would leak tokens, e-mail
    addresses or user IDs into application logs. Within one process the same
    value always gives the same digest, so a warning can still be matched to
    the full value logged at ``DEBUG``. Another process, or this one after a
    restart, gives another: the digest is an HMAC under a random key, since a
    plain hash of a key such as ``user:83117`` is undone by guessing (#638).

    The pair is logged at ``DEBUG`` here, whatever the caller logs: nothing
    else could tell which key a reference in a warning or an error stands for.
    """
    digest = hmac.digest(_LOG_REF_KEY, value.encode("utf-8", "surrogatepass"), "sha256")
    ref = digest.hex()[:12]
    logger.debug("key_ref=%s key=%s", ref, value)
    return ref


# Status replayed for entries stored before ``CacheEntry`` carried a status code.
DEFAULT_STATUS_CODE = 200

# Response header lines as ``(name, value)`` pairs, in the order sent.
HeaderPairs = tuple[tuple[str, str], ...]


def _header_pairs(
    headers: Mapping[str, str] | Iterable[tuple[str, str]] | None,
) -> HeaderPairs:
    """``headers`` as a tuple of ``(name, value)`` pairs.

    A mapping (the ``dict`` of 0.3.x) gives its items, so a name appears once.

    Raises:
        TypeError: If an item is not a ``tuple`` or ``list`` of two ``str``.
    """
    if headers is None or headers == ():
        return ()
    items = headers.items() if isinstance(headers, Mapping) else headers
    pairs = tuple(items)
    for pair in pairs:
        if (
            not isinstance(pair, (tuple, list))
            or len(pair) != 2  # noqa: PLR2004
            or not isinstance(pair[0], str)
            or not isinstance(pair[1], str)
        ):
            msg = "CacheEntry.headers must hold (str, str) pairs"
            raise TypeError(msg)
    return tuple((name, value) for name, value in pairs)


# The version each tag of an entry had when the entry was written.
TagVersions = tuple[tuple[str, str], ...]


@dataclass
class CacheEntry:
    """A cached response: fingerprint, raw body bytes, and how to replay it.

    ``status_code`` and ``headers`` default to a plain ``200`` with no extra
    headers, so entries built by older callers (and documents written by older
    releases) keep their previous behaviour.

    ``headers`` holds every header line the response is replayed with, as
    ``(name, value)`` pairs in the order sent, so a header sent more than once
    (several ``Link`` lines, say) is kept line by line. A mapping or any
    iterable of pairs is accepted and converted to a tuple; ``None`` means no
    headers.

    ``stored_at`` is when ``@cache`` stored the response, in epoch seconds
    from the wall clock (``time.time()``), since an entry written by one
    process or host may be served by another. It drives the ``Age`` header on
    a hit; ``None`` (entries written by older releases, and anything not
    stored by ``@cache``) sends no ``Age``.

    ``tags`` holds the version each of the entry's tags had when it was
    written, as ``(name, version)`` pairs. The entry is served only while
    those are still the current versions (see ``invalidate_tags``).

    ``stale_at`` is when a value written by ``get_or_set(stale_ttl=...)``
    turns stale, in epoch seconds from the wall clock. From then on only a
    ``get_or_set`` with ``stale_ttl`` uses it; every other read takes it as
    a miss. ``None`` for everything else.
    """

    fingerprint: str
    content: bytes
    media_type: str | None = None
    status_code: int = DEFAULT_STATUS_CODE
    headers: HeaderPairs = ()
    stored_at: float | None = None
    tags: TagVersions = ()
    stale_at: float | None = None

    def __post_init__(self) -> None:
        """Store ``headers`` and ``tags`` as tuples of pairs."""
        self.headers = _header_pairs(self.headers)
        self.tags = tuple((str(name), str(version)) for name, version in self.tags)


@dataclass
class CacheItem:
    """Cache item with optional expiry time.

    Args:
        value: The cached entry
        expiry: Epoch timestamp when this cache item expires (None = never expires)
    """

    value: CacheEntry
    expiry: float | None = None


# Fingerprint every backend reports for a key that holds an integer counter
# (see ``BaseCacheBackend.increment``). Counters surface through ``get()`` as a
# ``CacheEntry`` whose content is the decimal value, so delete/clear/monitoring
# treat them like any other entry.
COUNTER_FINGERPRINT = "counter"


def counter_entry(value: int) -> CacheEntry:
    """Wrap an integer counter in the entry model shared by every backend."""
    return CacheEntry(fingerprint=COUNTER_FINGERPRINT, content=str(value).encode())


# Trailing spaces are allowed because Memcached pads a value that DECR made
# shorter instead of resizing it (DECR on "10" leaves "9 "). At most 20
# digits, as many as a 64-bit counter has: int() refuses more than 4300, so a
# longer value would raise instead of reading as no counter (#636).
_COUNTER_PATTERN = re.compile(rb"-?[0-9]{1,20} *")


def parse_counter(raw: str | bytes) -> int | None:
    """The integer ``raw`` spells as a plain decimal, or ``None`` otherwise.

    Stricter than ``int()``: leading whitespace, underscores, a ``+`` sign and
    non-ASCII digits are rejected. Only the shapes the server-side ``INCR``
    family of Redis and Memcached leaves behind are accepted.
    """
    data = raw.encode() if isinstance(raw, str) else raw
    return int(data) if _COUNTER_PATTERN.fullmatch(data) else None


def counter_value(entry: CacheEntry) -> int:
    """Read the integer a counter entry holds.

    Raises:
        CacheXError: If the entry is not a counter, e.g. the key holds a
            cached response, even one whose body is a number.
    """
    value = parse_counter(entry.content)
    if entry.fingerprint != COUNTER_FINGERPRINT or value is None:
        msg = "Cache key holds a value that is not a counter"
        raise CacheXError(msg)
    return value
