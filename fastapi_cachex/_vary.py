"""The `vary=` request headers that `@cache` adds to a key."""

import hashlib
import hmac
import inspect
import os
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence

from fastapi import Request

from .exceptions import CacheXError

# RFC 9110 §5.1: a field name is a token.
_FIELD_NAME_CHARS = frozenset(
    "!#$%&'*+-.^_`|~0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
)


VaryNormaliser = Callable[[str], str | int]
"""What ``vary={name: normaliser}`` maps a header to.

It gets the header's value (lines joined with ``,``; ``""`` when missing) and
returns the key component's value, a ``str`` or an ``int``.
"""
Vary = Sequence[str] | Mapping[str, VaryNormaliser | None]


_ASYNC_NORMALISER_MSG = (
    "vary[{name!r}] must be a sync function returning a str or an int; an "
    "async normaliser is not supported"
)


def _validate_vary(vary: Vary | None) -> dict[str, VaryNormaliser | None]:
    """Check ``@cache(vary=...)``; return each name, first spelling, with its normaliser.

    A list gives every name ``None``, as a mapping does for a name mapped to
    ``None``: the header's own value goes into the key.

    Raises:
        CacheXError: If ``vary`` is a single string instead of a sequence or
            mapping of names, a name is not a non-empty header field name or
            is ``*``, or a mapping's value is neither callable nor ``None``,
            or is an ``async`` function.
    """
    if vary is None:
        return {}
    if isinstance(vary, Mapping):
        items = list(vary.items())
    elif isinstance(vary, (str, bytes)) or not isinstance(vary, Sequence):
        msg = (
            "vary must be a list of header names, e.g. vary=['Accept-Language'], "
            "or a mapping of header names to normalisers, "
            f"got {type(vary).__name__}"
        )
        raise CacheXError(msg)
    else:
        items = [(name, None) for name in vary]
    names: dict[str, tuple[str, VaryNormaliser | None]] = {}
    for name, normaliser in items:
        if not isinstance(name, str) or not name or not set(name) <= _FIELD_NAME_CHARS:
            msg = f"vary entries must be header field names, got {name!r}"
            raise CacheXError(msg)
        if name == "*":
            msg = "vary cannot contain '*': the key can only vary on named headers"
            raise CacheXError(msg)
        if normaliser is not None and not callable(normaliser):
            # Unreachable for type checkers; guards untyped callers.
            msg = (  # type: ignore[unreachable]
                f"vary[{name!r}] must be a callable taking the header value, "
                f"or None, got {type(normaliser).__name__}"
            )
            raise CacheXError(msg)
        if inspect.iscoroutinefunction(normaliser):
            raise CacheXError(_ASYNC_NORMALISER_MSG.format(name=name))
        names.setdefault(name.lower(), (name, normaliser))
    return dict(names.values())


# Request headers whose values are credentials: ``vary`` keys on a digest of
# the value instead of the value, so the key (shown by ``get_all_keys()``, the
# monitoring routes and the Redis/Memcached keyspace) never holds a token.
_HASHED_VARY_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        # The token header of the session middleware removed in 0.5.0. Apps
        # that still send it under their own session scheme keep the digest,
        # so upgrading never puts their tokens into keys.
        "x-session-token",
    }
)
_HASHED_VARY_MARKER = "sha256:"
# The digest under ``set_vary_secret()``. Another marker, so a reader of keys
# can tell the two kinds apart and they never collide.
_KEYED_VARY_MARKER = "hmac-sha256:"
# Words that mark a header as carrying a secret, such as `X-API-Key` or
# `X-Auth-Token`: `vary` hashes its value too, so following the advice to list
# the header that identifies the caller never puts an API key into the key
# (#574, #575). Only the name decides, so building and invalidating a key
# agree.
_SECRET_HEADER_WORDS = ("key", "token", "secret", "auth", "session", "password")

_VARY_SECRET_ENV = "FASTAPI_CACHEX_VARY_SECRET"  # noqa: S105 - its name
# As long as the SHA-256 output, the least RFC 2104 §3 advises. A caller knows
# their own token, so whoever can also read its digest can test guesses of the
# secret offline.
_MIN_VARY_SECRET_BYTES = 32
_vary_secret: bytes | None = None


def set_vary_secret(secret: str | None) -> None:
    """Key the digests that ``vary`` puts into keys for credential headers (#638).

    By default ``@cache(vary=["Authorization"])`` keys on the plain SHA-256 of
    the header, so whoever can read the keys can test guesses against it and
    recover a short API key or a weak password. With a secret set it is an
    HMAC-SHA256 under that secret, written ``hmac-sha256:<hex>`` instead of
    ``sha256:<hex>``, and a guess needs the secret too. ``None``, the
    default, goes back to the plain digest.

    Every process that serves the app or calls ``invalidate()`` or
    ``invalidate_path()`` with ``vary`` must have the same secret, also after a
    restart, so generate it once (``openssl rand -hex 32``) and keep it with
    the app's other secrets. Setting or changing it makes the entries keyed on
    a credential header miss once. It is read whenever a key is built, so it
    can be set in the lifespan; the environment variable
    ``FASTAPI_CACHEX_VARY_SECRET``, read once at import, sets it without code.
    Whitespace around it, such as the final newline of a file, is dropped.

    Raises:
        TypeError: If ``secret`` is neither a ``str`` nor ``None``.
        ValueError: If it is shorter than 32 bytes. Importing the package
            raises it too, for such a value (an empty one included) in the
            environment variable.
    """
    encoded = None
    if secret is not None:
        if not isinstance(secret, str):
            name = type(secret).__name__  # type: ignore[unreachable]
            msg = f"the vary secret must be a str or None, got {name}"
            raise TypeError(msg)
        encoded = secret.strip().encode("utf-8", "surrogatepass")
        if len(encoded) < _MIN_VARY_SECRET_BYTES:
            # Names both ways to set it, and never the value.
            msg = (
                f"the vary secret (set_vary_secret() or {_VARY_SECRET_ENV}) must "
                f"be at least {_MIN_VARY_SECRET_BYTES} bytes long; generate one "
                "with `openssl rand -hex 32`"
            )
            raise ValueError(msg)
    global _vary_secret  # noqa: PLW0603 - one process-wide setting
    _vary_secret = encoded


# A bad value stops the import: going on without the secret would quietly
# write the digests it was meant to protect.
set_vary_secret(os.environ.get(_VARY_SECRET_ENV))


def _is_secret_header(lowered: str) -> bool:
    """Whether ``vary`` keys header ``lowered`` on a digest of its value."""
    return lowered in _HASHED_VARY_HEADERS or any(
        word in lowered for word in _SECRET_HEADER_WORDS
    )


def _vary_components(
    request: Request, vary: Mapping[str, VaryNormaliser | None]
) -> list[str]:
    """The key components for ``@cache(vary=...)``: ``name=value`` each.

    The name is lower-cased and the value trimmed; repeated header lines are
    joined with ``,`` as RFC 9110 §5.3 allows, and a missing header gives an
    empty value, the same as an empty one. A normaliser then gets that value
    and returns what goes into the key. For a credential header
    (``Authorization``, ``Proxy-Authorization``, ``Cookie``, and any header
    whose name contains ``key``, ``token``, ``secret``, ``auth``, ``session``
    or ``password``, such as ``X-API-Key``) a non-empty value, normalised or
    not, is replaced by ``sha256:`` and its full hex SHA-256, or with
    ``set_vary_secret()`` by ``hmac-sha256:`` and its hex HMAC-SHA256; an
    empty or missing one stays ``name=``, so anonymous requests share one entry.

    Raises:
        CacheXError: If a normaliser returns something other than a ``str``
            or an ``int`` (a coroutine included).
    """
    components = []
    # Read once, so another thread changing it cannot mix both kinds in a key.
    secret = _vary_secret
    for name, normaliser in vary.items():
        lowered = name.lower()
        value = ",".join(line.strip() for line in request.headers.getlist(name))
        if normaliser is not None:
            normalised: object = normaliser(value)
            if inspect.iscoroutine(normalised):
                # Closed, so it does not also warn "never awaited".
                normalised.close()
                raise CacheXError(_ASYNC_NORMALISER_MSG.format(name=name))
            if isinstance(normalised, bool) or not isinstance(normalised, (str, int)):
                msg = (
                    f"the vary normaliser for {name!r} must return a str or an "
                    f"int, got {type(normalised).__name__}"
                )
                raise CacheXError(msg)
            # The value itself, not its repr: str() of a (str, Enum) member
            # is "Locale.EN", and of an IntEnum member before 3.11 its name.
            value = (
                str.__str__(normalised)
                if isinstance(normalised, str)
                else str(int(normalised))
            )
        if value and _is_secret_header(lowered):
            encoded = value.encode("utf-8", "surrogatepass")
            value = (
                _HASHED_VARY_MARKER + hashlib.sha256(encoded).hexdigest()
                if secret is None
                else _KEYED_VARY_MARKER + hmac.digest(secret, encoded, "sha256").hex()
            )
        components.append(f"{lowered}={value}")
    return components
