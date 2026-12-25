"""Generic application-level cache manager for FastAPI-CacheX."""

import asyncio
import contextlib
import contextvars
import dataclasses
import fnmatch
import functools
import hashlib
import inspect
import json
import logging
import secrets
import time
import warnings
from collections import deque
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Coroutine
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from datetime import date
from datetime import datetime
from datetime import timedelta
from decimal import Decimal
from enum import Enum
from typing import Any
from typing import Concatenate
from typing import NamedTuple
from typing import ParamSpec
from typing import Self
from typing import TypeVar
from typing import overload
from uuid import UUID

from pydantic import BaseModel
from pydantic import PydanticUserError
from pydantic import Secret
from pydantic import SecretBytes
from pydantic import SecretStr
from pydantic import TypeAdapter
from pydantic import ValidationError
from pydantic_core import PydanticSerializationError
from pydantic_core import to_jsonable_python

from . import _stored_response
from . import _tags
from ._coalesce import _claim_refresh
from ._coalesce import _release_refresh
from ._throttle import kind_of
from ._throttle import warn_throttled
from .backends.base import BaseCacheBackend
from .backends.base import validate_ttl
from .cache_key import GLOB_SPECIAL
from .events import _emit
from .events import _mute
from .events import _muted
from .exceptions import BackendUnavailableError
from .exceptions import LockTimeoutError
from .lock import CacheLock
from .proxy import BackendProxy
from .switch import is_enabled
from .types import CacheEntry
from .types import TagVersions
from .types import error_text
from .types import log_ref

logger = logging.getLogger(__name__)

# ``ValueError`` covers ``JSONDecodeError``, ``UnicodeDecodeError`` and a
# number past ``int()``'s digit limit; ``RecursionError`` is deep nesting.
# Each is a value someone else stored, so it reads as a miss (#636).
_DECODE_ERRORS = (AttributeError, ValueError, RecursionError)

# Keys currently held under a stampede-protection lock by the running task.
# Stored as a set of unique backend-and-key identifiers to skip locking on
# re-entrancy within the same task.
_HELD_LOCKS: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "_HELD_LOCKS", default=frozenset()
)


class _UnstorableValueError(TypeError, ValueError):
    """A value ``json.dumps`` refused with ``ValueError``: raised as both (#581)."""


class _DecodeLog:
    """Whether one ``get_or_set`` call has warned that it could not decode.

    Its reads (the first one, after taking the lock, while polling) all see
    the same key, so the call warns once and logs the others at DEBUG (#581).
    """

    __slots__ = ("warned",)

    def __init__(self) -> None:
        self.warned = False


# The _DecodeLog of the get_or_set read in progress, across the public get(),
# which a subclass may override; None for a plain get().
_DECODE_LOG: contextvars.ContextVar[_DecodeLog | None] = contextvars.ContextVar(
    "_DECODE_LOG", default=None
)

# Polling configuration for stampede protection waiters
_INITIAL_POLL_INTERVAL: float = 0.05
_MAX_POLL_INTERVAL: float = 0.5
_BACKOFF_FACTOR: float = 1.5
_JITTER_RATIO: float = 0.1

_system_random = secrets.SystemRandom()
_SENTINEL = object()


class _Tagged(NamedTuple):
    """What a ``get_or_set`` factory wrapped by ``_tagged`` returns."""

    value: Any
    # None: a tag got its version while the value was computed, possibly by an
    # invalidation, so the value is returned but not stored.
    versions: TagVersions | None


class _Stale(NamedTuple):
    """What a ``get_or_set`` factory wrapped by ``_turning_stale`` returns."""

    value: Any
    stale_at: float


def _turning_stale(
    factory: Callable[[], Any] | Callable[[], Awaitable[Any]], fresh_for: int
) -> Callable[[], Awaitable[_Stale]]:
    """``factory``, with the time its value turns stale (``stale_ttl``)."""

    async def turning_stale() -> _Stale:
        value = factory()
        if inspect.isawaitable(value):
            value = await value
        # Counted from when the value was made. The module's clock, read at
        # call time: tests move it.
        return _Stale(value, _stored_response._now() + fresh_for)  # noqa: SLF001

    return turning_stale


class _Watched:
    """A ``get_or_set`` factory that remembers the exception it raised.

    A refresh returns the stale value only when the factory itself failed:
    a backend error, or a value that cannot be stored, is raised as on a miss.
    """

    def __init__(
        self, factory: Callable[[], Any] | Callable[[], Awaitable[Any]]
    ) -> None:
        self.factory = factory
        self.error: Exception | None = None

    async def __call__(self) -> Any:
        try:
            value = self.factory()
            if inspect.isawaitable(value):
                value = await value
        except Exception as e:
            self.error = e
            raise
        return value


def _is_stale(entry: CacheEntry) -> bool:
    """Whether ``entry`` is kept only for ``get_or_set(stale_ttl=...)``."""
    return (
        entry.stale_at is not None and _stored_response._now() >= entry.stale_at  # noqa: SLF001
    )


T = TypeVar("T")
D = TypeVar("D")


# Every pydantic secret type, `Secret[int]` and the like included (#654).
_SECRETS = (SecretStr, SecretBytes, Secret)

_NOT_STORED = (Iterator, bytes, bytearray, memoryview, *_SECRETS)


# Values that neither are nor hold a secret, skipped by exact type.
_LEAVES = frozenset(
    {str, int, float, bool, type(None), bytes, date, datetime, timedelta, Decimal, UUID}
)


_UNDUMPED = object()


def _python_dump(value: Any) -> Any:
    """A model or dataclass as plain data, its secret objects kept.

    Dumped in python mode, where the secrets survive (the JSON form has
    already masked them); an excluded field is not in the dump, and is not
    stored either. A dataclass pydantic cannot build a schema for is read
    field by field instead. ``_UNDUMPED`` for a value pydantic cannot dump in
    this mode; the encoder may raise for it right after, or not (#730).
    """
    try:
        adapter = _adapter(type(value))
    except PydanticUserError:  # no schema: a field type pydantic lacks
        if isinstance(value, BaseModel):
            return dict(vars(value))
        return {
            field.name: getattr(value, field.name, None)
            for field in dataclasses.fields(value)
        }
    try:
        return adapter.dump_python(value, warnings=False)
    except (PydanticSerializationError, ValueError, TypeError):
        return _UNDUMPED


def _plain_dict(item: Any) -> bool:
    """Whether an item is a dict of only plain keys and values (a dumped row)."""
    return (
        type(item) is dict
        and _LEAVES.issuperset(map(type, item))
        and _LEAVES.issuperset(map(type, item.values()))
    )


def _push_inner(stack: list[Any], items: Iterable[Any]) -> None:
    """Push the items that are not plain values or plain dicts.

    A container of only plain values (the common case) is ruled out by one
    pass in C, and so is each row of a dumped list of models.
    """
    if not _LEAVES.issuperset(map(type, items)):
        stack.extend(
            item
            for item in items
            if type(item) not in _LEAVES and not _plain_dict(item)
        )


def _find_unkeyable(value: Any, *, iterators: bool | None) -> str | None:
    """What in a value would make a bad key: ``"secret"``, ``"iterator"`` or None.

    ``"unseen"`` if neither was found but a part of it cannot be dumped: only
    ``_wrote_a_mask`` can then tell.

    ``"secret"`` for a secret pydantic would write as its mask, and
    ``"iterator"`` for an iterator, looked for only if ``iterators`` is set.
    At any depth, dict keys included; a model or dataclass is looked through
    in its dumped form, so a field it leaves out does not count and one its
    serializer writes out does. The dump of an ``Iterable`` field is a lazy
    iterator: it is reported, not iterated (#673), unless ``iterators`` is None,
    which searches its items and so uses it up. Walked with a stack rather
    than by recursion, skipping plain values by their exact type: ``@cached``
    runs it on every call whose arguments ``_model_json`` cannot vouch for
    (#668). Each container is looked at once, so a cycle ends the walk.
    """
    stack = [value]
    lazy = (Iterator,) if iterators is None else ()
    containers = (list, tuple, set, frozenset, deque, *lazy)
    # Holds what it has seen, not just the ids: a dumped model is a new dict,
    # and once freed another could reuse its id and be skipped.
    seen: dict[int, Any] = {}
    while stack:
        item = stack.pop()
        if type(item) in _LEAVES:
            continue
        if isinstance(item, _SECRETS):
            return "secret"
        if iterators and _iterator_in(item):
            return "iterator"
        if id(item) in seen:
            continue
        seen[id(item)] = item
        if isinstance(item, Enum):  # an enum of enums included
            stack.append(item.value)
        elif isinstance(item, dict):
            _push_inner(stack, item)
            _push_inner(stack, item.values())
        elif isinstance(item, containers):
            _push_inner(stack, _items(item) if isinstance(item, Iterator) else item)
        elif isinstance(item, BaseModel) or (
            dataclasses.is_dataclass(item) and not isinstance(item, type)
        ):
            stack.append(_python_dump(item))
    return "unseen" if id(_UNDUMPED) in seen else None


def _wrote_a_mask(lent: "_Lent", value: Any, encoded: Any) -> bool:
    """Whether the JSON form of a value holds the mask of a secret in the value.

    For one ``_find_unkeyable`` could not see into: pydantic cannot dump a set
    of models in python mode, as a dict has no hash (#730). A secret alone is
    no reason to refuse, since the declared types may not write it; other text
    that equals its mask is taken for it. Not found is one that only a
    serializer creates or gets from a private or excluded attribute, nor an
    empty one: it is written as "", which is all over most values.
    """
    for item in _parts(value, lent.searched):
        if isinstance(item, _SECRETS):
            lent.masks.add(str(item))
            with contextlib.suppress(Exception):  # `SecretBytes`: not its str()
                form = _adapter(type(item)).dump_python(item, mode="json")
                if form != item.get_secret_value():
                    lent.masks.add(form)
    lent.masks.discard("")
    return bool(lent.masks) and any(
        isinstance(part, str) and part in lent.masks for part in _parts(encoded, {})
    )


def _parts(value: Any, seen: dict[int, Any]) -> Iterator[Any]:
    """A value and all it may write: fields, items and dict keys.

    Not what is in an object seen before, so that a cycle ends, and what the
    values of one ``json.dumps`` share is walked once.
    """
    stack = [value]
    while stack:
        item = stack.pop()
        yield item
        if type(item) in _LEAVES or id(item) in seen:
            continue
        seen[id(item)] = item
        if isinstance(item, dict):
            stack.extend(item)
            stack.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset, deque)):
            stack.extend(item)
        elif isinstance(item, _Kept):
            stack.extend(item.given)
        elif isinstance(item, Enum):
            stack.append(item.value)
        elif isinstance(item, BaseModel) or (
            dataclasses.is_dataclass(item) and not isinstance(item, type)
        ):
            stack.extend(_written_fields(item))
            for name in _computed_names(item.__class__):
                with contextlib.suppress(Exception):
                    stack.append(getattr(item, name))


@functools.lru_cache(maxsize=256)
def _computed_names(kind: Any) -> tuple[str, ...]:
    decorators = getattr(kind, "__pydantic_decorators__", None)
    return tuple(getattr(decorators, "computed_fields", ()))


def _items(dumped: Iterator[Any]) -> list[Any]:
    """The items of an ``Iterable`` field in a dump.

    None of an iterator that was not lent, which the encoder need not have
    read; pydantic's wrapper shows what it wraps only in its repr. Those up to
    one that cannot be dumped, like a set of models, with ``_UNDUMPED`` last.
    """
    items: list[Any] = []
    if _Kept.__name__ in repr(dumped):
        try:
            items.extend(dumped)
        except (PydanticSerializationError, ValueError, TypeError):
            items.append(_UNDUMPED)
    return items


class _Kept(Iterator[Any]):
    """Stands in for an iterator, and keeps what it gave to give it again."""

    def __init__(self, source: Iterator[Any]) -> None:
        self.source = source
        self.given: list[Any] = []
        self.failed: Exception | None = None
        self.start = self.at = 0
        self.lent: _Lent | None = None

    # As the iterator itself: a model or frozen dataclass is compared by it.
    def __eq__(self, other: object) -> bool:
        return self.source is (other.source if isinstance(other, _Kept) else other)

    def __hash__(self) -> int:
        return hash(self.source)

    def __next__(self) -> Any:
        if self.lent is not None and self.at == self.start:
            self.lent.moved.append(self)
        if self.at == len(self.given):
            if self.lent is not None and self.lent.ended:
                raise StopIteration
            self.given.append(self._from_source())
            if self.lent is not None:
                self.lent.swap((self.at, self.given[-1]), of=self.given)
        self.at += 1
        return self.given[self.at - 1]

    def _from_source(self) -> Any:
        if self.failed is not None:  # what it gave must not look like all
            raise self.failed.with_traceback(None)
        try:
            return next(self.source)
        except StopIteration:
            raise
        except Exception as e:
            self.failed = e
            raise


# Iterators read only by iterating; a file, say, has methods of its own.
_PLAIN_ITERATORS = {"builtins", "itertools", "pydantic_core._pydantic_core"}


class _Lent:
    """Lets the iterators in the values lent to it be read more than once.

    Encoding a value reads it twice, and what the first pass used up was
    missing from the second and from the caller's object (#677, #678). Until
    the ``with`` block ends, a ``_Kept`` takes the place of each iterator in a
    field of a model or dataclass, a list or a dict. It stays there if it was
    read. One block spans a whole ``json.dumps``, so that what several values
    refer to is walked once.
    """

    def __init__(self) -> None:
        self.kept: list[tuple[_Kept, Any, Any]] = []
        self.moved: list[_Kept] = []
        self.seen: dict[int, Any] = {}
        # Set to give only what was given before: what the encoder left unread
        # is not stored, so it is not searched either (it may have no end).
        self.ended = False
        # For `_wrote_a_mask`: the masks of the secrets found so far, and where.
        self.masks: set[str] = set()
        self.searched: dict[int, Any] = {}

    def lend(self, value: Any) -> bool:
        """Whether the value's type declares an ``Iterable``; if not, it is left alone."""
        kinds = (
            {*map(type, value)}
            if isinstance(value, (set, frozenset, deque))
            else {type(value)}
        )
        if not any(map(_declares_an_iterable, kinds)):
            return False
        self.swap((None, value), of=None)
        return True

    def swap(self, slot: tuple[Any, Any], *, of: Any) -> None:
        """Lend what is in a slot, a name or index and its value, of an object."""
        stack = [(of, *slot)]
        while stack:
            target, name, item = stack.pop()
            if type(item) in _LEAVES:
                continue
            if isinstance(item, _Kept) or (
                isinstance(item, Iterator)
                and type(item).__module__ in _PLAIN_ITERATORS
                and target is not None
            ):
                item = self._keep(target, name, item).given
            if id(item) not in self.seen:
                self.seen[id(item)] = item
                inside, slots = _slots(item)
                stack.extend((inside, *each) for each in slots)

    def _keep(self, target: Any, name: Any, source: Iterator[Any]) -> _Kept:
        kept = source if isinstance(source, _Kept) else _Kept(source)
        if kept.lent is not self:  # not yet read, if it is in several places
            kept.lent = self
            kept.start = kept.at
        self.kept.append((kept, target, name))
        _put(target, name, kept)
        return kept

    def rewind(self) -> None:
        """Have each iterator give its items from the start again."""
        while self.moved:
            kept = self.moved.pop()
            kept.at = kept.start

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.rewind()
        for kept, target, name in self.kept:
            kept.lent = None
            if not kept.given and kept.failed is None:
                _put(target, name, kept.source)


def _slots(item: Any) -> tuple[Any, list[tuple[Any, Any]]]:
    """What holds an object's values, and each value with its name or index.

    None for a tuple or a set, which cannot have one replaced.
    """
    if isinstance(item, BaseModel):
        extra = getattr(item, "__pydantic_extra__", None)
        return vars(item), [*vars(item).items(), ("__pydantic_extra__", extra)]
    if isinstance(item, (dict, list, tuple, set, frozenset, deque)):
        values = item.values() if isinstance(item, dict) else item
        if _LEAVES.issuperset(map(type, values)):
            return None, []
        fixed = isinstance(item, (tuple, set, frozenset))
        slots = item.items() if isinstance(item, dict) else enumerate(item)
        return None if fixed else item, [*slots]
    if dataclasses.is_dataclass(item) and not isinstance(item, type):
        fields = dataclasses.fields(item)
        return item, [(each.name, getattr(item, each.name, None)) for each in fields]
    return item, []


def _put(target: Any, name: Any, value: Any) -> None:
    if isinstance(target, (dict, list, deque)):
        target[name] = value
    elif target is not None:  # a dataclass, perhaps a frozen one
        object.__setattr__(target, name, value)


@functools.lru_cache(maxsize=256)
def _declares_an_iterable(kind: Any) -> bool:
    """Whether a model or dataclass has an ``Iterable`` field, at any depth."""
    if not (issubclass(kind, BaseModel) or dataclasses.is_dataclass(kind)):
        return False
    try:
        stack: list[Any] = [_adapter(kind).core_schema]
    except PydanticUserError:  # no schema
        return False
    seen = set()
    while stack:
        part = stack.pop()
        if id(part) in seen:
            continue
        seen.add(id(part))
        if isinstance(part, Mapping):
            if part.get("type") == "generator":
                return True
            stack.extend(part.values())
        elif isinstance(part, (list, tuple)):
            stack.extend(part)
    return False


def _iterator_in(item: Any) -> bool:
    """Whether an item is an iterator, or a model or dataclass holding one.

    Only the fields it writes out count. They are looked at before the dump,
    which a field serializer or a computed field reading the iterator would
    use up.
    """
    if isinstance(item, Iterator):
        return True
    return (
        isinstance(item, BaseModel)
        or (dataclasses.is_dataclass(item) and not isinstance(item, type))
    ) and any(isinstance(field, Iterator) for field in _written_fields(item))


@functools.lru_cache(maxsize=256)
def _written_names(kind: Any) -> tuple[str, ...]:
    """A model's or dataclass's field names, except ``exclude=True`` ones.

    Declared fields only: a ``cached_property`` or another attribute pydantic
    does not write is left out.
    """
    declared = getattr(kind, "__pydantic_fields__", None)
    if declared is None:  # a model on pydantic before 2.10
        declared = getattr(kind, "model_fields", {})
    excluded = {name for name, info in declared.items() if info.exclude}
    names = (
        declared
        if issubclass(kind, BaseModel)
        else [field.name for field in dataclasses.fields(kind)]
    )
    return tuple(name for name in names if name not in excluded)


def _written_fields(value: Any) -> list[Any]:
    """The values of a model's or dataclass's ``_written_names`` and extras."""
    names = _written_names(value.__class__)
    if isinstance(value, BaseModel):
        own = vars(value)
        extra = getattr(value, "__pydantic_extra__", None) or {}
        return [own[name] for name in names if name in own] + [*extra.values()]
    return [getattr(value, name, None) for name in names]


def _jsonable(lent: _Lent, value: Any) -> Any:
    """``json.dumps`` fallback: what pydantic would write for ``value``.

    Models, dataclasses, ``datetime``, ``Decimal``, ``UUID``, sets and the
    like. A value pydantic does not know either, or one it would not write
    faithfully, stays a ``TypeError``, as ``json.dumps`` raises on its own.
    """
    msg = f"Object of type {type(value).__name__} is not JSON serializable"
    # pydantic would write each of these, and none of them survives it: an
    # iterator (a generator, an open file) is consumed, bytes come back as
    # text, and a secret is stored as its mask.
    if isinstance(value, _NOT_STORED):
        raise TypeError(msg)
    try:
        if lent.lend(value):
            # Not a set as a whole: its dumped models are dicts, without a hash.
            dumped = (
                [
                    _python_dump(each)
                    if _declares_an_iterable(each.__class__)
                    else each
                    for each in value
                ]
                if isinstance(value, (set, frozenset, deque))
                else _python_dump(value)
            )
            lent.rewind()
            # Before the search: pydantic writes an iterator that cannot be
            # lent only once, and it should be stored rather than searched.
            encoded = to_jsonable_python(value)
            lent.rewind()
            lent.ended = True
            found = _find_unkeyable(dumped, iterators=None)
            lent.ended = False
        else:
            found = _find_unkeyable(value, iterators=False)
            encoded = None if found == "secret" else to_jsonable_python(value)
    except (PydanticSerializationError, ValueError) as e:
        raise TypeError(msg) from e
    secret = found == "secret" or (
        found == "unseen" and _wrote_a_mask(lent, value, encoded)
    )
    lent.rewind()
    if secret:
        # Stored as "**********", it would be read back, and validated by
        # type_=, as if that were the secret.
        msg = (
            f"Object of type {type(value).__name__} is not JSON serializable: "
            "it holds a SecretStr, SecretBytes or Secret, which would be stored as "
            "its mask. Exclude the field (model_dump(exclude=...)) or cache a "
            "dict you build yourself"
        )
        raise TypeError(msg)
    return encoded


@functools.lru_cache(maxsize=256)
def _cached_adapter(type_: Any) -> TypeAdapter[Any]:
    return TypeAdapter(type_)


def _adapter(type_: Any) -> TypeAdapter[Any]:
    """The ``TypeAdapter`` for ``type_``; building one is slow, so they are kept."""
    try:
        return _cached_adapter(type_)
    except TypeError:  # an unhashable annotation
        return TypeAdapter(type_)


# Hooks for tests to inject artificial clocks and sleeping
_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
_monotonic: Callable[[], float] = time.monotonic


def _validate_lock(lock: Any, *, allow_none: bool = False) -> None:
    if lock is None:
        if allow_none:
            return
        msg = "lock must be a bool, got None"
        raise TypeError(msg)
    if not isinstance(lock, bool):
        expected = "a bool or None" if allow_none else "a bool"
        msg = f"lock must be {expected}, got {type(lock).__name__}"
        raise TypeError(msg)


def _validate_get_or_set_args(
    lock: bool | None,
    ttl: int | timedelta | None,
    lock_ttl: int | timedelta | None,
    wait_timeout: float | None,
) -> tuple[int | None, int | None, float | None]:
    """Check ``get_or_set``'s arguments and return them normalised."""
    _validate_lock(lock, allow_none=True)
    validated_wait_timeout: float | None = None
    if wait_timeout is not None:
        if isinstance(wait_timeout, bool) or not isinstance(wait_timeout, (int, float)):
            msg = (
                f"wait_timeout must be a number of seconds or None, "
                f"got {type(wait_timeout).__name__}"
            )
            raise TypeError(msg)
        if wait_timeout <= 0:
            msg = f"wait_timeout must be greater than zero, got {wait_timeout!r}"
            raise ValueError(msg)
        validated_wait_timeout = float(wait_timeout)
    return validate_ttl(ttl), validate_ttl(lock_ttl), validated_wait_timeout


_P = ParamSpec("_P")
_R = TypeVar("_R")


# The methods whose first argument is the one key the call is about.
_KEYED = frozenset({"set", "add", "delete", "increment", "has", "get_or_set"})
# Set on an exception once it has been reported, so that a call made inside
# another (``clear()`` through ``clear_prefix()``, a factory reading through
# the same manager) is reported by the innermost one only.
_REPORTED = "_cachex_reported"


def _report_backend_error(error: BackendUnavailableError, key: str | None) -> None:
    """Emit the ``error`` event for ``error``, once per exception (#540)."""
    if _muted.get() or getattr(error, _REPORTED, False):
        # Muted: get_or_set is reading through get(), and reports it itself.
        return
    setattr(error, _REPORTED, True)
    _emit("error", "app", key)


def _reports_backend_errors(
    method: Callable[Concatenate["CacheManager", _P], Coroutine[Any, Any, _R]],
) -> Callable[Concatenate["CacheManager", _P], Coroutine[Any, Any, _R]]:
    """Report a backend that could not be reached as an ``error`` event (#540).

    The exception is raised as before.
    """
    keyed = method.__name__ in _KEYED

    @functools.wraps(method)
    async def wrapper(
        self: "CacheManager", /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _R:
        try:
            return await method(self, *args, **kwargs)
        except BackendUnavailableError as e:
            key = (args[0] if args else kwargs.get("key")) if keyed else None
            _report_backend_error(e, key if isinstance(key, str) else None)
            raise

    return wrapper


class CacheManager:
    """Provides convenient get/set/delete access to the configured cache backend.

    Unlike the ``@cache`` decorator (which caches HTTP response bodies),
    ``CacheManager`` is a thin, JSON-serializing wrapper for caching arbitrary
    application values under a dedicated key namespace.
    """

    def __init__(
        self,
        backend: BaseCacheBackend | None = None,
        key_prefix: str = "cache:",
        default_ttl: int | timedelta | None = None,
        *,
        lock: bool = True,
        lock_ttl: int | timedelta = 60,
    ) -> None:
        r"""Initialize CacheManager.

        Args:
            backend: Cache backend instance. If None, uses BackendProxy.get().
            key_prefix: Prefix prepended to all logical keys in the cache backend.
            default_ttl: Default TTL applied when set() is called without an
                explicit ttl, in seconds or as a ``timedelta``. None means no
                expiry by default.
            lock: Whether get_or_set() uses distributed locking by default to
                prevent cache stampedes (default: True). Pass ``False`` to
                compute on every concurrent miss without the extra backend
                round trips.
            lock_ttl: Default TTL for stampede protection locks, in seconds
                or as a ``timedelta`` (default: 60).

        Raises:
            BackendNotFoundError: If ``backend`` is None and no backend has
                been set with ``BackendProxy.set()``.
            TypeError: If ``lock`` is not a bool, or ``default_ttl``
                or ``lock_ttl`` is not an int or a ``timedelta``.
            ValueError: If ``default_ttl`` or ``lock_ttl`` is zero, negative,
                larger than ``MAX_TTL`` or not a whole number of seconds, or
                ``lock_ttl`` is None.

        Warns:
            UserWarning: If ``key_prefix`` contains a glob metacharacter
                (``*``, ``?``, ``[``, ``]`` or ``\``). ``clear_pattern()`` then
                lists every key and filters in Python instead of handing the
                pattern to the backend.
        """
        self.backend = backend if backend is not None else BackendProxy.get()
        self.key_prefix = key_prefix
        self.default_ttl = validate_ttl(default_ttl)

        _validate_lock(lock)

        if lock_ttl is None:
            # Unreachable for type checkers; guards untyped callers.
            msg = "lock_ttl must be a positive int, got None"  # type: ignore[unreachable]
            raise ValueError(msg)
        self.lock: bool = lock
        self.lock_ttl: int = validate_ttl(lock_ttl)

        if self._prefix_has_glob:
            warnings.warn(
                f"CacheManager key_prefix {key_prefix!r} contains a glob "
                "metacharacter, so clear_pattern() will list every key in the "
                "backend and filter them in Python, which is slower on Redis "
                "than a server-side SCAN MATCH. Use a prefix without any of "
                "*?[]\\ to keep the fast path.",
                UserWarning,
                stacklevel=2,
            )

    @property
    def _prefix_has_glob(self) -> bool:
        return not GLOB_SPECIAL.isdisjoint(self.key_prefix)

    def _cache_key(self, key: str) -> str:
        return f"{self.key_prefix}{key}"

    @staticmethod
    def _encode(value: Any) -> CacheEntry:
        try:
            with _Lent() as lent:
                default = functools.partial(_jsonable, lent)
                content = json.dumps(value, default=default).encode("utf-8")
        except ValueError as e:
            # An int over the interpreter's digit limit, or a circular
            # reference: still a value that cannot be stored, which the docs
            # and the other cases report as TypeError (#581). Still a
            # ValueError too, so code catching what it raised before works.
            msg = f"the value cannot be stored as JSON: {e}"
            raise _UnstorableValueError(msg) from e
        fingerprint = hashlib.sha256(content).hexdigest()
        return CacheEntry(fingerprint=fingerprint, content=content)

    @overload
    async def get(self, key: str, default: Any = None) -> Any: ...

    @overload
    async def get(
        self, key: str, default: None = None, *, type_: type[T]
    ) -> T | None: ...

    @overload
    async def get(self, key: str, default: D, *, type_: type[T]) -> T | D: ...

    @overload
    async def get(self, key: str, default: Any = None, *, type_: Any) -> Any: ...

    async def get(self, key: str, default: Any = None, *, type_: Any = None) -> Any:
        """Retrieve and JSON-decode a cached value.

        Args:
            key: Logical cache key (without the manager's prefix).
            default: Value returned when the key is missing, expired, or the
                stored content cannot be decoded.
            type_: A type to validate the decoded value into, with pydantic:
                a model, a dataclass, ``datetime``, ``list[Model]``, anything
                ``pydantic.TypeAdapter`` accepts. ``await cache.get("user:1",
                type_=User)`` returns a ``User`` (or ``default``). A stored
                value that does not fit the type, say one written before a
                field was added, counts as a decode failure; so does a stored
                ``None``, unless the type allows it (``User | None``).

        Returns:
            The cached value, or ``default`` on a miss or decode failure.
        """
        try:
            cached = await self.backend.get(self._cache_key(key))
            if cached is not None and (
                _is_stale(cached)
                or (cached.tags and await _tags.outdated(self.backend, {key: cached}))
            ):
                cached = None
        except BackendUnavailableError as e:
            # Inline, not ``_reports_backend_errors``: the overloads above
            # need the implementation's own signature.
            _report_backend_error(e, key)
            raise
        if cached is None:
            _emit("miss", "app", key)
            return default
        return self._decode(key, cached, default, type_)

    @staticmethod
    def _decode(key: str, cached: CacheEntry, default: Any, type_: Any) -> Any:
        """The value in ``cached``, or ``default`` if it cannot be decoded."""
        try:
            if type_ is None:
                value = json.loads(cached.content)
            else:
                # As JSON, not as the decoded Python value: a strict model
                # takes a datetime or a tuple from JSON, and refuses a str
                # or a list.
                value = _adapter(type_).validate_json(cached.content)
        except (*_DECODE_ERRORS, ValidationError) as e:
            _emit("miss", "app", key)
            # Keys often embed user IDs or e-mails: only a digest at WARNING.
            key_ref = log_ref(key)
            if isinstance(e, ValidationError) and not any(
                err["type"] == "json_invalid" for err in e.errors()
            ):
                # Valid JSON of another shape: usually a schema change (#630).
                name = type_.__qualname__ if isinstance(type_, type) else repr(type_)
                what = f"Cached value does not match type_={name}"
            else:
                what = "Failed to decode cached value"
            log = _DECODE_LOG.get()
            if log is None or not log.warned:
                logger.warning("%s; key_ref=%s", what, key_ref)
                if log is not None:
                    log.warned = True
            logger.debug("%s; key_ref=%s key=%s", what, key_ref, key)
            return default
        _emit("hit", "app", key)
        return value

    @_reports_backend_errors
    async def set(
        self,
        key: str,
        value: Any,
        ttl: int | timedelta | None = None,
        *,
        tags: Iterable[str] | None = None,
    ) -> None:
        """JSON-encode and store a value in the cache.

        Args:
            key: Logical cache key (without the manager's prefix).
            value: A JSON-serializable Python value, or one pydantic can
                turn into JSON (a model, a ``datetime``, a ``UUID``, a set).
            ttl: Time-to-live in seconds or as a ``timedelta``. If None, uses
                ``self.default_ttl`` (which itself defaults to no expiry).
            tags: Names the value can be invalidated by, with
                ``invalidate_tags()``. It reads as a miss once any of them
                has been invalidated since it was written.

        Raises:
            TypeError: If ``value`` cannot be encoded as JSON, or ``ttl`` is
                not an int or a ``timedelta``.
            ValueError: If ``ttl`` is zero, negative, larger than ``MAX_TTL``
                or not a whole number of seconds.
        """
        effective_ttl = validate_ttl(ttl if ttl is not None else self.default_ttl)
        entry = self._encode(value)
        entry.tags = await _tags.current_versions(
            self.backend, _tags.validate_tags(tags)
        )

        await self.backend.set(self._cache_key(key), entry, ttl=effective_ttl)
        logger.debug("Cache SET; key=%s ttl=%s", key, effective_ttl)
        _emit("store", "app", key)

    @overload
    async def get_many(
        self, /, keys: Iterable[str], *, type_: type[T]
    ) -> dict[str, T]: ...

    @overload
    async def get_many(
        self, /, keys: Iterable[str], *, type_: Any = None
    ) -> dict[str, Any]: ...

    @_reports_backend_errors
    async def get_many(
        self, keys: Iterable[str], *, type_: Any = None
    ) -> dict[str, Any]:
        """Retrieve several values in one backend call.

        Args:
            keys: Logical cache keys (without the manager's prefix). A key
                given twice is read once.
            type_: A type to validate each value into, as for ``get()``.

        Raises:
            TypeError: If ``keys`` is a single ``str`` instead of an iterable
                of keys.

        Returns:
            The values found, by key. A key that is missing, expired, or
            whose stored content cannot be decoded (or does not fit
            ``type_``) is left out, so a stored ``None`` can be told from a
            miss.
        """
        if isinstance(keys, (str, bytes)):
            # A str is an iterable of its characters: one key each.
            msg = "keys must be an iterable of keys, not a single str"
            raise TypeError(msg)
        by_cache_key = {self._cache_key(key): key for key in keys}
        cached = await self.backend.get_many(by_cache_key)
        invalidated = await _tags.outdated(self.backend, cached)
        values: dict[str, Any] = {}
        for cache_key, key in by_cache_key.items():
            if (
                cache_key not in cached
                or cache_key in invalidated
                or _is_stale(cached[cache_key])
            ):
                continue
            value = self._decode(key, cached[cache_key], _SENTINEL, type_)
            if value is not _SENTINEL:
                values[key] = value
        return values

    @_reports_backend_errors
    async def set_many(
        self, mapping: Mapping[str, Any], ttl: int | timedelta | None = None
    ) -> None:
        """JSON-encode and store several values in one backend call.

        Every value is encoded before anything is stored, so a value that
        cannot be encoded stores nothing. Whether the backend then writes
        the batch as a whole is up to the backend: memory and Redis do,
        Memcached does not (see ``BaseCacheBackend.set_many``).

        Args:
            mapping: Values by logical cache key (without the manager's
                prefix); each value as for ``set()``.
            ttl: Time-to-live of every value, in seconds or as a
                ``timedelta``. If None, uses ``self.default_ttl``.

        Raises:
            TypeError: If a value cannot be encoded as JSON, or ``ttl`` is
                not an int or a ``timedelta``.
            ValueError: If ``ttl`` is zero, negative, larger than ``MAX_TTL``
                or not a whole number of seconds.
        """
        effective_ttl = validate_ttl(ttl if ttl is not None else self.default_ttl)
        entries = {
            self._cache_key(key): self._encode(value) for key, value in mapping.items()
        }
        await self.backend.set_many(entries, ttl=effective_ttl)
        logger.debug("Cache SET_MANY; count=%s ttl=%s", len(entries), effective_ttl)

    @_reports_backend_errors
    async def add(
        self, key: str, value: Any, ttl: int | timedelta | None = None
    ) -> bool:
        """Store a value only if the key is not already in the cache.

        The check and the write are one atomic backend operation
        (``set_if_absent``), so of several concurrent callers adding the same
        key exactly one gets ``True``. Use it to do something once per key,
        such as sending a webhook or recording a first occurrence.

        An expired key counts as absent. A key holding a value that cannot be
        decoded still exists, so ``add()`` returns ``False`` for it, whereas
        ``get()`` and ``get_or_set()`` treat it as a miss.

        Args:
            key: Logical cache key (without the manager's prefix).
            value: A JSON-serializable Python value, or one pydantic can
                turn into JSON (a model, a ``datetime``, a ``UUID``, a set).
            ttl: Time-to-live in seconds or as a ``timedelta``. If None, uses
                ``self.default_ttl`` (which itself defaults to no expiry).

        Returns:
            True if the value was stored, False if the key already existed.

        Raises:
            TypeError: If ``value`` cannot be encoded as JSON, or ``ttl`` is
                not an int or a ``timedelta``.
            ValueError: If ``ttl`` is zero, negative, larger than ``MAX_TTL``
                or not a whole number of seconds.
        """
        effective_ttl = validate_ttl(ttl if ttl is not None else self.default_ttl)
        entry = self._encode(value)

        cache_key = self._cache_key(key)
        added = await self.backend.set_if_absent(cache_key, entry, ttl=effective_ttl)
        if not added:
            # A value that is stale, or whose tag was invalidated, reads as
            # absent, so it does not keep the key: it is replaced, unless
            # someone else just did.
            existing = await self.backend.get(cache_key)
            if existing is not None and (
                _is_stale(existing)
                or await _tags.outdated(self.backend, {key: existing})
            ):
                added = await self.backend.set_if_equals(
                    cache_key, existing, entry, ttl=effective_ttl
                )
        logger.debug("Cache ADD; key=%s ttl=%s added=%s", key, effective_ttl, added)
        return added

    @_reports_backend_errors
    async def delete(self, key: str) -> bool:
        """Remove a value from the cache.

        Args:
            key: Logical cache key (without the manager's prefix).

        Returns:
            True if the key existed and was deleted, False otherwise.
        """
        if await self.backend.get_and_delete(self._cache_key(key)) is None:
            return False
        logger.debug("Cache DELETE; key=%s", key)
        _emit("invalidate", "app", key)
        return True

    @_reports_backend_errors
    async def increment(
        self, key: str, delta: int = 1, ttl: int | timedelta | None = None
    ) -> int:
        """Atomically add ``delta`` to the counter at ``key`` and return it.

        The backend's atomic ``increment()`` under this manager's prefix, for
        quotas and rate limits. A missing key counts as 0. ``ttl`` applies
        when the counter is created and later calls keep that expiry, so the
        counter lives in a fixed window. ``get()`` reads the counter as an
        ``int``, and ``delete()`` and the ``clear*`` methods remove it.

        Args:
            key: Logical cache key (without the manager's prefix).
            delta: Amount to add; may be negative or zero (zero reads the
                counter, creating it at 0).
            ttl: Time-to-live of a newly created counter, in seconds or as a
                ``timedelta``. If None, uses ``self.default_ttl``.

        Returns:
            The counter's value after the change.

        Raises:
            CacheXError: If ``key`` holds a value that is not a counter, or
                the result would leave the counter's range (see
                ``BaseCacheBackend.increment``).
            TypeError: If ``delta`` is not an int, or ``ttl`` is not an int
                or a ``timedelta``.
            ValueError: If ``ttl`` is zero, negative, larger than ``MAX_TTL``
                or not a whole number of seconds.
        """
        effective_ttl = validate_ttl(ttl if ttl is not None else self.default_ttl)
        return await self.backend.increment(
            self._cache_key(key), delta, ttl=effective_ttl
        )

    @_reports_backend_errors
    async def has(self, key: str) -> bool:
        """Check whether a key exists in the cache without decoding its value.

        Args:
            key: Logical cache key (without the manager's prefix).

        Returns:
            True if the key exists, has not expired and none of its tags
            has been invalidated.
        """
        cached = await self.backend.get(self._cache_key(key))
        return (
            cached is not None
            and not _is_stale(cached)
            and not await _tags.outdated(self.backend, {key: cached})
        )

    async def _entry(self, key: str) -> CacheEntry | None:
        """The stored entry, unless one of its tags was invalidated since."""
        entry = await self.backend.get(self._cache_key(key))
        if (
            entry is not None
            and entry.tags
            and await _tags.outdated(self.backend, {key: entry})
        ):
            return None
        return entry

    def _fresh_for(
        self, ttl: int | None, stale_ttl: int | timedelta | None
    ) -> int | None:
        """With ``stale_ttl``, the seconds after which a value is stale."""
        if validate_ttl(stale_ttl) is None:
            return None
        fresh_for = ttl if ttl is not None else self.default_ttl
        if fresh_for is None:
            msg = "stale_ttl needs a ttl, or a default_ttl on the manager"
            raise ValueError(msg)
        return fresh_for

    async def _lookup_or_refresh(  # noqa: PLR0913
        self,
        key: str,
        factory: Callable[[], Any] | Callable[[], Awaitable[Any]],
        ttl: int | None,
        type_: Any,
        *,
        lock_ttl: int | None,
        watched: _Watched | None,
        log: _DecodeLog,
    ) -> Any:
        """``_lookup`` for ``stale_ttl``: a stale value is refreshed or returned.

        ``_SENTINEL`` on a miss, as ``_lookup``.
        """
        entry = await self._entry(key)
        if entry is None:
            return _SENTINEL
        token = _DECODE_LOG.set(log)
        try:
            with _mute():
                cached = self._decode(key, entry, _SENTINEL, type_)
        finally:
            _DECODE_LOG.reset(token)
        if cached is _SENTINEL:
            return _SENTINEL
        if not _is_stale(entry):
            _emit("hit", "app", key)
            return cached
        return await self._refresh_or_stale(
            key,
            factory,
            ttl,
            type_,
            stale=cached,
            lock_ttl=lock_ttl,
            watched=watched,
        )

    async def _refresh_or_stale(  # noqa: PLR0913
        self,
        key: str,
        factory: Callable[[], Any] | Callable[[], Awaitable[Any]],
        ttl: int | None,
        type_: Any,
        *,
        stale: Any,
        lock_ttl: int | None,
        watched: _Watched | None,
    ) -> Any:
        """Replace a value past its ttl, or return it as it is (``stale_ttl``).

        The caller that claims the key runs ``factory``, in this process and,
        with ``lock_ttl``, across the processes sharing the backend. Everyone
        else gets ``stale`` without waiting, and so does the claimant when
        the caller's own factory (``watched``) raises: the value is known, and
        the next caller tries again. Any other error is raised as on a miss.
        """
        cache_key = self._cache_key(key)
        if not _claim_refresh(self.backend, cache_key):
            _emit("stale", "app", key)
            return stale
        held: CacheLock | None = None
        try:
            if lock_ttl is not None:
                lock = CacheLock(name=cache_key, ttl=lock_ttl, backend=self.backend)
                if not await lock.acquire(blocking=False):
                    _emit("stale", "app", key)
                    return stale
                held = lock
            # As a winner of the miss path: a factory that asks for the same
            # key again must not wait for the lock held here.
            token = _HELD_LOCKS.set(
                _HELD_LOCKS.get() | {f"{id(self.backend)}:{cache_key}"}
            )
            try:
                return await self._compute_and_store(key, factory, ttl, type_)
            finally:
                _HELD_LOCKS.reset(token)
        except Exception as e:
            if watched is None or e is not watched.error:
                raise
            # No traceback: a failing upstream fails every refresh.
            _emit("stale", "app", key)
            warn_throttled(
                logger,
                "Refreshing a stale value failed (%s: %r); returning it; key_ref=%s",
                type(e).__name__,
                error_text(e),
                log_ref(key),
                # The factory is a wrapper by now, so tell upstreams apart by
                # how they fail.
                source=kind_of(e),
            )
            return stale
        finally:
            _release_refresh(self.backend, cache_key)
            if held is not None:
                try:
                    await held.release()
                except Exception as e:  # noqa: BLE001 - it expires by itself
                    warn_throttled(
                        logger,
                        "Failed to release the refresh lock (%s: %r) for key_ref=%s",
                        type(e).__name__,
                        error_text(e),
                        log_ref(key),
                        exc_info=e,
                    )

    async def _lookup(self, key: str, type_: Any, log: _DecodeLog) -> Any:
        """``get()`` for ``get_or_set``: the value, or ``_SENTINEL`` on a miss.

        ``type_`` is passed only when given, so a subclass that overrides
        ``get()`` with the signature it had before 0.5.5 keeps working.
        ``log`` is the call's, shared by all its reads.
        """
        # Muted: get_or_set reports its own hit or miss, once per call. Every
        # caller returns a value found here at once, so this is that hit.
        token = _DECODE_LOG.set(log)
        try:
            with _mute():
                if type_ is None:
                    cached = await self.get(key, default=_SENTINEL)
                else:
                    cached = await self.get(key, default=_SENTINEL, type_=type_)
        finally:
            _DECODE_LOG.reset(token)
        if cached is not _SENTINEL:
            _emit("hit", "app", key)
        return cached

    def _tagged(
        self,
        factory: Callable[[], Any] | Callable[[], Awaitable[Any]],
        names: tuple[str, ...],
    ) -> Callable[[], Awaitable["_Tagged"]]:
        """``factory``, with the versions of ``names`` read before it runs.

        Before, not after: a value computed from data that an invalidation
        has since replaced must not be stored under the version that
        invalidation set.
        """

        async def tagged() -> _Tagged:
            before = await _tags.versions_before(self.backend, names)
            value = factory()
            if inspect.isawaitable(value):
                value = await value
            return _Tagged(value, await _tags.versions_to_record(self.backend, before))

        return tagged

    @_reports_backend_errors
    async def invalidate_tags(self, *tags: str) -> None:
        """Invalidate every value stored under any of ``tags``.

        Values written with ``tags=`` read as a miss from now on, on every
        backend, Memcached included; they stay in the backend until they
        expire. The tags are shared with ``@cache(tags=...)`` routes on the
        same backend, so this is the same as ``fastapi_cachex.invalidate_tags``
        on this manager's backend.

        Raises:
            TypeError: If a tag is not a ``str``.
            ValueError: If a tag is empty.
        """
        await _tags.invalidate(self.backend, tags)
        logger.debug("Cache INVALIDATE_TAGS; tags=%s", tags)

    async def _compute_and_store(
        self,
        key: str,
        factory: Callable[[], Any] | Callable[[], Awaitable[Any]],
        ttl: int | None,
        type_: Any = None,
        *,
        store: bool = True,
    ) -> Any:
        # This call computes the value: the miss. One that waits for another
        # caller's value never gets here, and is reported as a hit.
        _emit("miss", "app", key)
        value = factory()
        if inspect.isawaitable(value):
            value = await value
        stale_at: float | None = None
        if isinstance(value, _Stale):
            value, stale_at = value.value, value.stale_at
        versions: TagVersions | None = ()
        if isinstance(value, _Tagged):
            value, versions = value.value, value.versions

        effective_ttl = ttl if ttl is not None else self.default_ttl
        entry = self._encode(value)
        if store and versions is not None:
            entry.tags = versions
            entry.stale_at = stale_at
            await self.backend.set(self._cache_key(key), entry, ttl=effective_ttl)
            logger.debug("Cache SET; key=%s ttl=%s", key, effective_ttl)
            _emit("store", "app", key)
        # What a later hit returns. A factory whose value does not fit type_
        # is a bug in the caller, so this ValidationError is not caught.
        if type_ is None:
            return json.loads(entry.content)
        return _adapter(type_).validate_json(entry.content)

    async def _execute_as_winner(  # noqa: PLR0913
        self,
        key: str,
        factory: Callable[[], Any] | Callable[[], Awaitable[Any]],
        ttl: int | None,
        lock_instance: CacheLock,
        *,
        type_: Any,
        log: _DecodeLog,
    ) -> Any:
        lock_id = f"{id(self.backend)}:{self._cache_key(key)}"
        token = _HELD_LOCKS.set(_HELD_LOCKS.get() | {lock_id})
        try:
            cached = await self._lookup(key, type_, log)
            if cached is not _SENTINEL:
                return cached
            return await self._compute_and_store(key, factory, ttl, type_)
        finally:
            try:
                try:
                    await lock_instance.release()
                except Exception as e:  # noqa: BLE001 - it expires by itself
                    warn_throttled(
                        logger,
                        "Failed to release stampede protection lock (%s: %r) for "
                        "key_ref=%s",
                        type(e).__name__,
                        error_text(e),
                        log_ref(key),
                        exc_info=e,
                    )
            finally:
                _HELD_LOCKS.reset(token)

    async def _poll_for_value(  # noqa: PLR0913
        self,
        key: str,
        factory: Callable[[], Any] | Callable[[], Awaitable[Any]],
        ttl: int | None,
        lock_ttl: int,
        wait_timeout: float | None,
        *,
        raise_on_timeout: bool,
        type_: Any,
        log: _DecodeLog,
    ) -> Any:
        start = _monotonic()
        interval = _INITIAL_POLL_INTERVAL
        while True:
            if wait_timeout is not None:
                elapsed = _monotonic() - start
                if elapsed >= wait_timeout:
                    cached = await self._lookup(key, type_, log)
                    if cached is not _SENTINEL:
                        return cached
                    if raise_on_timeout:
                        key_ref = log_ref(key)
                        logger.debug(
                            "Cache stampede wait timed out; key_ref=%s key=%s",
                            key_ref,
                            key,
                        )
                        msg = (
                            f"Waiting for a cache key timed out after "
                            f"{wait_timeout}s (key_ref={key_ref})"
                        )
                        raise LockTimeoutError(msg)
                    warn_throttled(
                        logger,
                        "Cache stampede wait timeout exceeded for key_ref=%s; computing directly",
                        log_ref(key),
                    )
                    return await self._compute_and_store(key, factory, ttl, type_)

            jitter = _system_random.uniform(
                -interval * _JITTER_RATIO, interval * _JITTER_RATIO
            )
            sleep_time = max(0.0, interval + jitter)
            if wait_timeout is not None:
                remaining = wait_timeout - elapsed
                sleep_time = min(sleep_time, remaining)
            await _sleep(sleep_time)

            interval = min(interval * _BACKOFF_FACTOR, _MAX_POLL_INTERVAL)

            # 1. Check cache, return on hit
            cached = await self._lookup(key, type_, log)
            if cached is not _SENTINEL:
                return cached

            # 2. Otherwise try to take lock
            lock_instance = CacheLock(
                name=self._cache_key(key),
                ttl=lock_ttl,
                backend=self.backend,
            )
            if await lock_instance.acquire(blocking=False):
                return await self._execute_as_winner(
                    key, factory, ttl, lock_instance, type_=type_, log=log
                )

    @overload
    async def get_or_set(
        self,
        /,
        key: str,
        factory: Callable[[], Any] | Callable[[], Awaitable[Any]],
        ttl: int | timedelta | None = None,
        *,
        lock: bool | None = None,
        lock_ttl: int | timedelta | None = None,
        wait_timeout: float | None = None,
        raise_on_timeout: bool = False,
        type_: type[T],
        tags: Iterable[str] | None = None,
        stale_ttl: int | timedelta | None = None,
    ) -> T: ...

    @overload
    async def get_or_set(
        self,
        /,
        key: str,
        factory: Callable[[], Any] | Callable[[], Awaitable[Any]],
        ttl: int | timedelta | None = None,
        *,
        lock: bool | None = None,
        lock_ttl: int | timedelta | None = None,
        wait_timeout: float | None = None,
        raise_on_timeout: bool = False,
        type_: Any = None,
        tags: Iterable[str] | None = None,
        stale_ttl: int | timedelta | None = None,
    ) -> Any: ...

    @_reports_backend_errors
    async def get_or_set(  # noqa: PLR0913
        self,
        key: str,
        factory: Callable[[], Any] | Callable[[], Awaitable[Any]],
        ttl: int | timedelta | None = None,
        *,
        lock: bool | None = None,
        lock_ttl: int | timedelta | None = None,
        wait_timeout: float | None = None,
        raise_on_timeout: bool = False,
        type_: Any = None,
        tags: Iterable[str] | None = None,
        stale_ttl: int | timedelta | None = None,
    ) -> Any:
        """Get a cached value, computing and storing it via ``factory`` on a miss.

        ``factory`` is only invoked when ``key`` is missing, expired, or its
        stored content cannot be decoded; on a hit the cached value is
        returned directly. While caching is switched off (``set_enabled``),
        it is invoked on every call and nothing is read or stored.

        When stampede protection is enabled (via ``lock=True`` or the
        manager's ``lock`` default), concurrent misses for the same key acquire
        a distributed lock built on :class:`~fastapi_cachex.lock.CacheLock`.
        The winner re-checks the cache, invokes ``factory``, stores the result,
        and releases the lock. Waiting callers poll the cache with exponential
        backoff and jitter until the value appears, taking over the lock if the
        winner fails or the lock lease expires.

        Re-entrant calls to ``get_or_set()`` for the same key within the
        current task skip locking to prevent self-deadlock.

        Ensure ``lock_ttl`` exceeds the expected execution time of ``factory``.
        If ``factory`` outlives ``lock_ttl``, the lock expires mid-run and a
        waiting caller may start a second computation.

        A miss returns the value as it will be read back from the cache, not
        the object ``factory`` returned: it goes through the same JSON
        round-trip as a hit, so a tuple comes back as a list and integer
        dict keys as strings, and a pydantic model, a ``datetime`` or a
        ``UUID`` as the plain JSON value pydantic writes for it. Pass
        ``type_`` to get the typed value back on a miss and on a hit alike.
        A value neither JSON nor pydantic can encode raises ``TypeError``
        only after ``factory`` has run; nothing is stored.

        Args:
            key: Logical cache key (without the manager's prefix).
            factory: Zero-argument callable that produces the JSON-serializable
                value to cache on a miss. If it returns an awaitable (an async
                function, or a lambda or ``functools.partial`` wrapping one),
                the result is awaited.
            ttl: Time-to-live for a newly created value, in seconds or as a
                ``timedelta``. If None, uses ``self.default_ttl``.
            lock: Whether to use distributed locking for stampede protection.
                If None, inherits the manager's ``lock`` setting.
            lock_ttl: Upper bound for the lock lease, in seconds or as a
                ``timedelta``. If None, inherits the manager's ``lock_ttl``.
            wait_timeout: Maximum seconds waiting callers poll the cache before
                timing out. If None, callers wait without a fixed deadline,
                bounded by the holder's lock lease, and attempt to take over the
                lock if it expires.
            raise_on_timeout: If True, raise :exc:`~fastapi_cachex.exceptions.LockTimeoutError`
                when ``wait_timeout`` elapses. If False (default), log a warning and
                fall back to invoking ``factory`` directly.
            type_: A type to validate the value into, as for ``get()``. A
                cached value that does not fit it counts as a miss and is
                recomputed.
            tags: Names the value can be invalidated by, as for ``set()``.
                Their versions are read before ``factory`` runs, so a value
                computed before an invalidation is not served after it.
            stale_ttl: Keep the value this much longer than ``ttl``, in
                seconds or as a ``timedelta``, and use it past ``ttl`` as a
                stale value: the first caller to find it stale runs
                ``factory`` and stores the result, while the callers that
                arrive meanwhile get the stale value at once; and if
                ``factory`` raises, that caller gets the stale value too,
                with a warning logged (a backend error, or a value that
                cannot be stored or does not fit ``type_``, is raised as on
                a miss). One refresh per key runs at a time
                in a process, and with ``lock`` across the processes that
                share the backend. Needs a ``ttl`` (or the manager's
                ``default_ttl``). Every other read (``get()``, ``has()``,
                a ``get_or_set()`` without ``stale_ttl``) takes a stale
                value as a miss.

        Returns:
            The cached value (existing or newly created), JSON-decoded in
            both cases.

        Raises:
            TypeError: If the value produced by ``factory`` cannot be encoded as JSON,
                or if ``lock``, ``ttl``, ``lock_ttl``, or ``wait_timeout``
                have invalid types.
            ValueError: If ``ttl``, ``lock_ttl``, or ``wait_timeout`` is zero or
                negative, or ``ttl`` or ``lock_ttl`` is larger than ``MAX_TTL``
                or a ``timedelta`` that is not a whole number of seconds.
            LockTimeoutError: If ``raise_on_timeout=True`` and waiting exceeds ``wait_timeout``.
            pydantic.ValidationError: If the value ``factory`` produced does
                not fit ``type_``. It has been stored by then.
        """
        ttl, lock_ttl, validated_wait_timeout = _validate_get_or_set_args(
            lock, ttl, lock_ttl, wait_timeout
        )
        names = _tags.validate_tags(tags)
        fresh_for = self._fresh_for(ttl, stale_ttl)
        watched: _Watched | None = None
        if fresh_for is not None:
            factory = watched = _Watched(factory)
            # What the backend keeps the value for.
            ttl = validate_ttl(fresh_for + validate_ttl(stale_ttl))  # type: ignore[operator]
        if not is_enabled():
            # Caching is switched off: no read, no lock, no write. The value
            # still takes the JSON round trip, so it has the shape of a hit.
            return await self._compute_and_store(key, factory, ttl, type_, store=False)
        if names:
            factory = self._tagged(factory, names)
        if fresh_for is not None:
            factory = _turning_stale(factory, fresh_for)
        use_lock = self.lock if lock is None else lock
        lock_id = f"{id(self.backend)}:{self._cache_key(key)}"
        effective_lock_ttl = self.lock_ttl if lock_ttl is None else lock_ttl
        # A re-entrant call for a key this task holds skips the lock.
        use_lock = use_lock and lock_id not in _HELD_LOCKS.get()
        log = _DecodeLog()
        if fresh_for is None:
            cached = await self._lookup(key, type_, log)
        else:
            cached = await self._lookup_or_refresh(
                key,
                factory,
                ttl,
                type_,
                lock_ttl=effective_lock_ttl if use_lock else None,
                watched=watched,
                log=log,
            )
        if cached is not _SENTINEL:
            return cached

        if not use_lock:
            return await self._compute_and_store(key, factory, ttl, type_)

        lock_instance = CacheLock(
            name=self._cache_key(key),
            ttl=effective_lock_ttl,
            backend=self.backend,
        )
        if await lock_instance.acquire(blocking=False):
            return await self._execute_as_winner(
                key, factory, ttl, lock_instance, type_=type_, log=log
            )

        return await self._poll_for_value(
            key,
            factory,
            ttl,
            effective_lock_ttl,
            validated_wait_timeout,
            raise_on_timeout=raise_on_timeout,
            type_=type_,
            log=log,
        )

    @_reports_backend_errors
    async def clear_pattern(self, pattern: str) -> int:
        r"""Clear all keys under this manager's namespace matching a glob pattern.

        Only ``pattern`` is a glob; ``self.key_prefix`` is always matched
        literally.

        When ``key_prefix`` holds no glob metacharacter (``*?[]\``), this
        delegates to the backend's native ``clear_pattern`` (e.g. Redis
        ``SCAN MATCH``), and ``pattern`` uses the backend's glob syntax.

        Otherwise it cannot pass the prefix to the backend as a glob, so it
        lists every key with ``get_all_keys()``, keeps those that start with
        ``key_prefix`` and whose remainder matches ``pattern`` under
        ``fnmatch.fnmatchcase``, and removes them with ``delete_many()``. That
        is slower on Redis, and ``pattern`` is then fnmatch syntax rather than
        Redis glob: no backslash escapes, and ``[!a]`` rather than ``[^a]``
        for negation. The constructor warns about such a prefix.

        Backends without key enumeration (e.g. Memcached) cannot honor either
        path and return 0 with a ``RuntimeWarning``.

        Args:
            pattern: Glob pattern (relative to ``self.key_prefix``) to match
                against, e.g. ``"user:*"``.

        Returns:
            Number of cache entries cleared.
        """
        match_pattern = self._cache_key(pattern)
        if self._prefix_has_glob:
            prefix = self.key_prefix
            keys = await self.backend.get_all_keys()
            cleared = await self.backend.delete_many(
                key
                for key in keys
                if key.startswith(prefix)
                and fnmatch.fnmatchcase(key.removeprefix(prefix), pattern)
            )
        else:
            cleared = await self.backend.clear_pattern(match_pattern)
        logger.debug(
            "Cache CLEAR_PATTERN; pattern=%s removed=%s", match_pattern, cleared
        )
        return cleared

    @_reports_backend_errors
    async def clear_prefix(self, prefix: str | None = None) -> int:
        """Clear all keys under this manager's namespace matching a sub-prefix.

        Built on ``get_all_keys()`` and ``delete_many()``, so on a backend
        without key enumeration (e.g. Memcached) it clears nothing and returns
        0, with a ``RuntimeWarning``.

        Args:
            prefix: Optional additional prefix (relative to ``self.key_prefix``)
                to restrict which keys are cleared. If None, clears everything
                under ``self.key_prefix``.

        Returns:
            Number of cache entries cleared.
        """
        match_prefix = self._cache_key(prefix or "")
        keys = await self.backend.get_all_keys()
        removed = await self.backend.delete_many(
            key for key in keys if key.startswith(match_prefix)
        )
        logger.debug("Cache CLEAR_PREFIX; prefix=%s removed=%s", match_prefix, removed)
        return removed

    @_reports_backend_errors
    async def clear(self) -> int:
        """Clear all keys under this manager's namespace.

        Same as ``clear_prefix()`` with no prefix, so it is a no-op on a
        backend without key enumeration (e.g. Memcached).

        Returns:
            Number of cache entries cleared.
        """
        return await self.clear_prefix()
