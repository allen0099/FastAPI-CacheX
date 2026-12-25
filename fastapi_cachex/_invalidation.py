"""``invalidate``, ``invalidate_tags`` and ``invalidate_path`` (#562)."""

import logging
from collections.abc import Mapping
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlencode

from fastapi import Request

from . import _tags
from ._key_builders import _append_key_components
from ._key_builders import _build_key
from ._key_builders import _resolve_key_builder
from ._vary import Vary
from ._vary import _validate_vary
from ._vary import _vary_components
from .cache_key import _decoded_path
from .events import _emit
from .exceptions import BackendNotFoundError
from .exceptions import CacheXError
from .proxy import BackendProxy
from .types import CacheKeyBuilder

# One logger for the decorator and the modules split from it.
logger = logging.getLogger("fastapi_cachex.cache")

# A write changes the data behind both, so invalidation clears both (#576).
_OTHER_SCHEME = {"http": "https", "https": "http"}
_DEFAULT_PORT = {"http": b":80", "https": b":443"}


def _with_both_schemes(request: Request) -> list[Request]:
    """``request``, and the same request over the other of http and https.

    A ``Host`` that names the first scheme's default port loses it, as the
    key drops it for that scheme: ``http`` with ``example.com:80`` stands for
    ``https`` with ``example.com``, the key a real https request builds.
    """
    scheme = str(request.scope.get("scheme", "http")).lower()
    other = _OTHER_SCHEME.get(scheme)
    if other is None:
        return [request]
    port = _DEFAULT_PORT[scheme]
    headers = [
        (name, value.removesuffix(port) if name == b"host" else value)
        for name, value in request.scope.get("headers", [])
    ]
    scope = {**request.scope, "scheme": other, "headers": headers}
    return [request, Request(scope, request.receive)]


async def invalidate(
    request: Request,
    key_builder: CacheKeyBuilder | None = None,
    vary: Vary | None = None,
    *,
    sort_query: bool | None = None,
) -> bool:
    """Invalidate the cache entry a ``@cache``-decorated route would use.

    Builds the same cache key the ``@cache`` decorator would build for
    ``request`` (via ``key_builder`` or ``default_key_builder``) and deletes
    it from the configured backend. Use this after a mutation to bust the
    cache for a specific cached route response. The key holds the scheme, so
    the entry of the same request over the other of http and https is
    deleted too: a write makes both stale. The two deletes are separate: if
    the backend fails on the second, the first has already happened.

    Args:
        request: The request whose cache key should be invalidated: a
            request with the method, path and query of the cached one. From
            another handler (a ``PUT`` that changes the resource), use
            ``invalidate_path()``, which builds that request.
        key_builder: Custom key builder used by the target route's ``@cache``
            decorator, if any. If None, uses ``default_key_builder``. Must be
            a sync callable returning a ``str``, as for ``@cache``.
        vary: The target route's ``vary``, if any: the same list of names
            or mapping of names to normalisers, so the same component is
            built. Only the variant selected by ``request``'s own values for
            those headers is deleted; ``clear_path()`` clears every variant of a path.
            Credential headers (``Authorization``, ``Cookie``, ...) are
            hashed exactly as ``@cache`` hashes them, so pass a request
            carrying the same header value, and in another process set the
            same ``set_vary_secret()``, if the app sets one.
        sort_query: The target route's ``sort_query``. By default the query
            is sorted as ``@cache`` sorts it, so ``?b=2&a=1`` deletes the
            entry stored for ``?a=1&b=2``. It is not read from the route: for
            a route with ``sort_query=False`` pass ``False`` here too, or the
            key will not match.

    Returns:
        True if a cache entry existed and was deleted, for either scheme;
        False otherwise.

    Raises:
        CacheXError: If ``vary`` is not a list of header names or a mapping
            of names to normalisers, if a normaliser returns something other
            than a ``str`` or an ``int``, if ``sort_query`` is not a ``bool``
            or is passed with ``key_builder``, if ``key_builder`` is an
            ``async`` callable, or if it returns something other than a
            ``str``. Raised before the
            backend is touched.
        TypeError: If ``request`` is not a ``Request`` (a path string, for
            example).
    """
    if not isinstance(request, Request):
        msg = (  # type: ignore[unreachable]
            f"invalidate() takes the Request of the cached route, not "
            f"{request!r}; to clear a path, use invalidate_path(request, path) "
            "in a handler, or the backend's clear_path(path)"
        )
        raise TypeError(msg)
    builder = _resolve_key_builder(key_builder, sort_query)
    vary_names = _validate_vary(vary)
    # A builder that leaves the scheme out gives one key for both.
    cache_keys = list(
        dict.fromkeys(
            _append_key_components(
                _build_key(builder, variant), _vary_components(variant, vary_names)
            )
            for variant in _with_both_schemes(request)
        )
    )

    try:
        cache_backend = BackendProxy.get()
    except BackendNotFoundError:
        return False

    deleted = False
    for cache_key in cache_keys:
        if await cache_backend.get_and_delete(cache_key) is not None:
            deleted = True
            logger.debug("Cache INVALIDATE; key=%s", cache_key)
            _emit("invalidate", "http", cache_key)
    if not deleted:
        if key_builder is None and request.method != "GET":
            # Only GET responses are stored, and the default key holds the
            # method, so this key can never exist: say so instead of
            # returning a False that reads like "nothing was cached".
            logger.warning(
                "invalidate() was given a %s request: its key cannot match a "
                "cached GET. Use invalidate_path(request, path) to delete the "
                "entry of a GET route from another handler.",
                request.method,
            )
        return False
    return True


async def invalidate_tags(*tags: str) -> None:
    """Invalidate every entry stored under any of ``tags``.

    Entries of ``@cache(tags=...)`` routes and values written with
    ``CacheManager.set(..., tags=...)``, ``get_or_set(..., tags=...)`` or
    ``@cached(tags=...)`` on the same backend share one set of tags. They
    read as a miss from now on, on every backend, Memcached included; the
    entries themselves stay in the backend until they expire.

    Without a backend there is nothing to invalidate, as for ``invalidate()``.

    Raises:
        TypeError: If a tag is not a ``str``.
        ValueError: If a tag is empty.
    """
    try:
        cache_backend = BackendProxy.get()
    except BackendNotFoundError:
        return
    await _tags.invalidate(cache_backend, tags)
    logger.debug("Cache INVALIDATE_TAGS; tags=%s", tags)


async def invalidate_path(
    request: Request,
    path: str,
    key_builder: CacheKeyBuilder | None = None,
    vary: Vary | None = None,
    *,
    query: str | Mapping[str, Any] | Sequence[tuple[str, Any]] | None = None,
    sort_query: bool | None = None,
) -> bool:
    """Invalidate the entry a cached ``GET`` of ``path`` would use.

    For the handler that changes a resource (a ``PUT``, ``POST`` or
    ``DELETE``) and has to drop the cached ``GET`` of it. ``invalidate()``
    with that handler's own request deletes nothing, since it builds the key
    of the ``PUT``. This builds the request ``invalidate()`` needs: the
    current one with the method ``GET`` and the given path and query, so the
    host and the headers a ``vary`` route keys on stay those of the caller.
    As with ``invalidate()``, the entry is deleted for both http and https::

        @app.put("/items/{item_id}")
        async def update_item(item_id: int, request: Request):
            await save(item_id)
            await invalidate_path(request, f"/items/{item_id}")

    Args:
        request: The current request. Its method, path and query are
            replaced; everything else in its scope (host, scheme, headers,
            and also ``path_params`` and ``state``, which a custom
            ``key_builder`` may read) stays the caller's.
        path: The path of the cached request as its handler sees it:
            already percent-decoded, so build it from the decoded values
            (``f"/items/{item_id}"``), and with the prefix of a mounted app
            included. It may carry a query string (``"/items?page=2"``), so
            a literal ``?`` inside the path is written ``%3F``, as current
            Starlette's ``request.url.path`` writes it; ``%23`` and ``%5C``
            likewise stand for ``#`` and a backslash. Each of the three
            also stands for itself, and the entries of both readings are
            deleted. Any other ``%`` is literal: pass ``"/files/100%"`` for
            the decoded path ``/files/100%``.
        key_builder: As for ``invalidate()``.
        vary: As for ``invalidate()``.
        query: The query of the cached request, when it is not part of
            ``path``: a string as it appears in the URL, percent-encoded
            (``"page=2"``), or a mapping or a sequence of pairs, which
            ``urllib.parse.urlencode`` encodes. Without one,
            the entry stored for the path without a query is deleted.
        sort_query: As for ``invalidate()``.

    Returns:
        True if a cache entry existed and was deleted, for either scheme;
        False otherwise.

    Raises:
        CacheXError: If ``path`` does not start with ``/``, if a query is
            given both in ``path`` and as ``query``, or as ``invalidate()``
            raises it.
    """
    path, _, embedded_query = path.partition("?")
    if not path.startswith("/"):
        msg = f"path must start with '/', got {path!r}"
        raise CacheXError(msg)
    if embedded_query and query is not None:
        msg = "pass the query either in path or as query, not both"
        raise CacheXError(msg)
    if query is None:
        query_string = embedded_query
    elif isinstance(query, str):
        query_string = query.removeprefix("?")
    else:
        query_string = urlencode(query, doseq=True)
    deleted = False
    # Decoded values as they are: decoding further would turn a literal "%25"
    # into "%". A "%3F", "%23" or "%5C" names the "?", "#" or "\\" that
    # `request.url.path` writes so, and also a literal one (#637): both go.
    for each in dict.fromkeys((_decoded_path(path), path)):
        scope = {
            **request.scope,
            "method": "GET",
            "path": each,
            "raw_path": None,  # the caller's would name another path
            "query_string": query_string.encode("utf-8"),
        }
        caller = Request(scope, request.receive)
        if await invalidate(caller, key_builder, vary, sort_query=sort_query):
            deleted = True
    return deleted
