"""The HTTP cache key: one type that builds, encodes and parses it.

``@cache``, ``build_cache_key()``, ``invalidate()``, ``clear_path()`` and the
monitoring routes all go through ``CacheKey``, so the format is defined here
and nowhere else.
"""

import hashlib
import re
from dataclasses import dataclass
from dataclasses import field
from operator import itemgetter
from typing import ClassVar
from urllib.parse import urlencode

from fastapi import Request

from .types import CACHE_KEY_SEPARATOR
from .types import HTTP_KEY_FORMAT_TAG
from .types import escape_key_component
from .types import unescape_key_component

# Format tag, scheme, method, host, path and query: a key never has fewer
# components.
_MIN_PARTS = 6

# The port a scheme implies when the Host header names none.
_DEFAULT_PORTS = {"http": "80", "https": "443", "ws": "80", "wss": "443"}

# What `request.url.path` writes for a `?`, `#` or `\` of the decoded path on
# current Starlette (#637): a caller passing a path in that form means them.
_URL_PATH_ESCAPES = re.compile("%(3F|23|5C)")
_URL_PATH_ESCAPE = re.compile("%(?:3F|23|5C)")


def _decoded_path(path: str) -> str:
    """``path`` with ``request.url.path``'s ``%3F``, ``%23`` and ``%5C`` decoded.

    So a path written as ``request.url.path`` shows it names the decoded path
    the key holds. Any other ``%`` is taken as it is.
    """
    return _URL_PATH_ESCAPES.sub(lambda match: chr(int(match.group(1), 16)), path)


# A query component longer than this many bytes is stored as its digest.
_QUERY_HASH_THRESHOLD = 200

# Marks a hashed query. A query as sent never starts with it: the encoding
# writes ``:`` as ``%3A``.
_QUERY_HASH_PREFIX = "sha256:"

# Characters that are live in a Redis glob pattern. `CacheManager` checks its
# prefix against the same set (fnmatch treats the backslash literally, but a
# prefix holding one still cannot be passed through to Redis unescaped).
GLOB_SPECIAL = frozenset("*?[]\\")


def escape_glob(text: str) -> str:
    """Backslash-escape ``text`` so a Redis glob pattern matches it literally."""
    return "".join(f"\\{ch}" if ch in GLOB_SPECIAL else ch for ch in text)


def _query_component(request: Request, sort_query: bool) -> str:
    """The query string as it appears in the key.

    Starlette parses the query (blank values kept, empty ``&&`` segments
    dropped, names and values percent-decoded) and ``str()`` re-encodes the
    pairs in the order sent. ``sort_query`` stable-sorts the same decoded
    pairs by name before encoding them the same way, so only the order of
    differently named parameters changes: repeated values of one name keep
    their relative order, and an already sorted query gives the unsorted key.

    A query longer than 200 bytes (``_QUERY_HASH_THRESHOLD``) is replaced by
    ``sha256:`` and its full hex digest, so a client cannot make the query
    part of the key arbitrarily long; the digest is taken after sorting, so
    reordered long queries still share a key.
    """
    if sort_query:
        query = urlencode(sorted(request.query_params.multi_items(), key=itemgetter(0)))
    else:
        query = str(request.query_params)
    encoded = query.encode()
    if len(encoded) > _QUERY_HASH_THRESHOLD:
        return _QUERY_HASH_PREFIX + hashlib.sha256(encoded).hexdigest()
    return query


def _host_component(request: Request) -> str:
    """The ``Host`` header as it appears in the key.

    Hostnames are case-insensitive (RFC 9110 section 4.2.3), and an empty port
    or the scheme's default one (``:80`` for http, ``:443`` for https) names
    the same origin as no port (RFC 3986 section 6.2.3). So the host is
    lower-cased and such a port dropped, and every spelling of one origin
    shares an entry. An IPv6 literal keeps its brackets. The scheme is the
    one the app sees (the ASGI scope's ``scheme``, which ``request.url``
    also uses); behind a TLS-terminating proxy that is ``http`` unless the
    proxy's headers are applied. A missing ``Host`` header gives
    ``unknown``.
    """
    host = request.headers.get("host")
    if host is None:
        return "unknown"
    host = host.lower()
    name, colon, port = host.rpartition(":")
    # No colon, no name before it, or the last colon is inside an IPv6
    # literal (``[::1]``) or an unbracketed one (not a valid Host, kept as
    # sent): no port to drop.
    bracketed = name.startswith("[") and name.endswith("]")
    if not colon or not name or (":" in name and not bracketed):
        return host
    if port in ("", _DEFAULT_PORTS.get(request.scope.get("scheme", "http"))):
        return name
    return host


def _scheme_component(request: Request) -> str:
    """The scheme as it appears in the key: the one the app sees.

    The ASGI scope's ``scheme``, which ``request.url`` also uses; behind a
    TLS-terminating proxy that is ``http`` unless the proxy's headers are
    applied. A response cached for ``http`` is never served to ``https``,
    whose absolute links it may carry (#576).
    """
    return str(request.scope.get("scheme", "http")).lower()


def _component_text(component: str | int) -> str:
    """``component`` as key text: a ``str`` as is, an ``int`` in decimal.

    Raises:
        TypeError: For anything else, ``bool`` included.
    """
    if isinstance(component, bool) or not isinstance(component, (str, int)):
        msg = (
            "build_cache_key components must be str or int, "
            f"got {type(component).__name__}"
        )
        raise TypeError(msg)
    return str(component)


@dataclass(frozen=True)
class CacheKey:
    """An HTTP cache key, decoded into its components.

    The string form is ``http:v3|scheme|method|host|path|query``, followed by
    one component per ``extra`` item. The leading ``FORMAT_TAG`` names the key
    format; a later format gets another tag, so its keys never collide with
    these and ``clear_pattern(f"{CacheKey.FORMAT_TAG}|*")`` removes every key
    of this one. ``path`` is the decoded path the router matched
    (``scope["path"]``), not ``request.url.path``, which writes some
    characters in a way two different paths can share (#637). ``scheme``
    (keyword-only), ``method``, ``host``, ``path`` and every
    ``extra`` item hold the plain text and are percent-encoded by ``to_str()``
    (see ``escape_key_component``), so a client-controlled value cannot
    contain the separator; a method token may contain ``|``. ``query`` is
    kept URL-encoded, as it appears in the key; ``from_request()`` stores a
    query longer than 200 bytes as ``sha256:`` and its hex digest instead,
    which no query as sent can look like.

    Build one from a request with ``from_request()`` and turn a stored key
    back into one with ``parse()``::

        key = CacheKey.from_request(request, request.state.tenant_id)
        await backend.delete(key.to_str())

        parsed = CacheKey.parse(stored_key)
        if parsed is not None:
            print(parsed.path, parsed.extra)

    Raises:
        ValueError: If ``query`` contains the separator. It is not
            percent-encoded, so the key could not be parsed back. A query
            taken from a request never does: Starlette encodes ``|``.
    """

    method: str
    host: str
    path: str
    query: str = ""
    extra: tuple[str, ...] = ()
    # Keyword-only and required: a key built by hand for one scheme must say
    # which (#576), and the positional fields keep their order.
    scheme: str = field(kw_only=True)

    FORMAT_TAG: ClassVar[str] = HTTP_KEY_FORMAT_TAG

    def __post_init__(self) -> None:
        """Reject a ``query`` the string form could not keep apart."""
        if CACHE_KEY_SEPARATOR in self.query:
            msg = f"CacheKey.query cannot contain {CACHE_KEY_SEPARATOR!r}"
            raise ValueError(msg)

    @classmethod
    def from_request(
        cls, request: Request, *components: str | int, sort_query: bool = True
    ) -> "CacheKey":
        """The key ``@cache`` stores ``request`` under, plus extra components.

        ``build_cache_key(request, *components, sort_query=...)`` is
        ``CacheKey.from_request(...).to_str()``; see it for the arguments.

        Raises:
            TypeError: If a component is not a ``str`` or ``int``.
        """
        return cls(
            scheme=_scheme_component(request),
            method=request.method,
            host=_host_component(request),
            path=request.scope["path"],
            query=_query_component(request, sort_query),
            extra=tuple(_component_text(component) for component in components),
        )

    def to_str(self) -> str:
        """The key as stored in the backend."""
        return CACHE_KEY_SEPARATOR.join(
            [
                self.FORMAT_TAG,
                escape_key_component(self.scheme),
                escape_key_component(self.method),
                escape_key_component(self.host),
                escape_key_component(self.path),
                self.query,
                *(escape_key_component(part) for part in self.extra),
            ]
        )

    @classmethod
    def parse(cls, key: str) -> "CacheKey | None":
        """Decode a stored HTTP key, or return ``None`` for any other key.

        ``key`` is the logical key, without a backend's ``key_prefix``. Only
        a key that starts with ``FORMAT_TAG`` and has at least a scheme,
        method, host, path and query is an HTTP key. ``CacheManager`` and
        ``CacheLock`` keys, keys written by 0.3.x (``method|||host|||path|||query``)
        or by 0.4.0 to 0.6.x (``http:v2|...``, no scheme), and keys from a key
        builder that does not use ``build_cache_key`` are not.
        """
        parts = key.split(CACHE_KEY_SEPARATOR)
        if (
            len(parts) < _MIN_PARTS
            or parts[0] != cls.FORMAT_TAG
            or not parts[1]
            or not parts[2]
        ):
            return None
        return cls(
            scheme=unescape_key_component(parts[1]),
            method=unescape_key_component(parts[2]),
            host=unescape_key_component(parts[3]),
            path=unescape_key_component(parts[4]),
            query=parts[5],
            extra=tuple(unescape_key_component(part) for part in parts[6:]),
        )

    @staticmethod
    def is_for_path(key: str, path: str, include_params: bool) -> bool:
        """Whether ``key`` is an HTTP key for ``path``, as ``clear_path`` matches.

        ``path`` is the decoded path, as the handler sees it; ``%3F``,
        ``%23`` and ``%5C``, as ``request.url.path`` writes ``?``, ``#`` and a
        backslash, match those characters as well as themselves. Without ``include_params`` only
        a key with an empty query matches.
        """
        parsed = CacheKey.parse(key)
        return (
            parsed is not None
            and parsed.path in {path, _decoded_path(path)}
            and (include_params or not parsed.query)
        )

    @staticmethod
    def path_glob(path: str) -> str:
        """A Redis glob that matches every HTTP key for ``path``.

        ``path`` is matched literally: glob characters in it are escaped. The
        glob cannot pin the path to its component, so it also matches keys
        that have the same text in another one; ``parse()`` each match and
        compare ``path`` to keep only the right ones. Backends put their own
        ``key_prefix`` in front.
        """
        # Either reading of a "%3F", "%23" or "%5C" (see `_decoded_path`).
        escaped = "*".join(
            escape_glob(escape_key_component(piece))
            for piece in _URL_PATH_ESCAPE.split(path)
        )
        sep = CACHE_KEY_SEPARATOR
        tag = escape_glob(CacheKey.FORMAT_TAG)
        return f"{tag}{sep}*{sep}*{sep}*{sep}{escaped}{sep}*"
