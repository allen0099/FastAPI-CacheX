"""Backend proxy for managing cache backend instances."""

from __future__ import annotations

import threading
from logging import getLogger
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar
from typing import Generic
from typing import NoReturn
from typing import TypeVar

from .backends import BaseCacheBackend
from .backends import MemoryBackend
from .exceptions import BackendNotFoundError
from .exceptions import ProxyNotSetError

if TYPE_CHECKING:
    from collections.abc import Callable

ProxyInstance = TypeVar("ProxyInstance")

logger = getLogger(__name__)


class ProxyMeta(type):
    """Metaclass for BackendProxy to prevent instantiation."""

    def __call__(cls) -> NoReturn:
        """Prevent instantiation of BackendProxy."""
        msg = "Proxy class cannot be instantiated. Use static methods instead."
        raise TypeError(msg)


class ProxyBase(Generic[ProxyInstance], metaclass=ProxyMeta):
    """Abstract base class for proxy classes."""

    _instance: ProxyInstance | None = None
    # Raised by `get()` while no instance is set.
    _not_set_error: ClassVar[type[BackendNotFoundError]] = ProxyNotSetError
    # Appended to the "no instance set" message: how to set one (#581).
    _not_set_hint: ClassVar[str] = ""
    # What `set()` refuses: a class, or an object without these methods (a
    # name passed by mistake), which would fail on every later use, far from
    # the call (#625). Duck-typed instances and test mocks still pass: an
    # isinstance check would break them, which waits for a minor release.
    _instance_type: ClassVar[type[Any] | None] = None
    _required_methods: ClassVar[tuple[str, ...]] = ()
    # Serialises `get_or_create`. A threading lock, because the sync FastAPI
    # dependencies built on it run in worker threads. One per class, so a
    # factory may call another proxy's `get_or_create` (the default
    # `CacheManager` needs a backend) without deadlocking.
    _create_lock: ClassVar[threading.Lock] = threading.Lock()

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Give every proxy class its own creation lock."""
        super().__init_subclass__(**kwargs)
        cls._create_lock = threading.Lock()

    @classmethod
    def get(cls) -> ProxyInstance:
        """Get the current instance of the proxy.

        Returns:
            The current instance

        Raises:
            ProxyNotSetError: If no instance is set (``BackendNotFoundError``
                for ``BackendProxy``)
        """
        if cls._instance is None:
            msg = f"No instance set for proxy {cls.__name__}{cls._not_set_hint}"
            raise cls._not_set_error(msg)
        return cls._instance

    @classmethod
    def get_or_create(cls, factory: Callable[[], ProxyInstance]) -> ProxyInstance:
        """Return the current instance, creating and registering one if unset.

        The check and the registration happen under the class's lock, so
        concurrent first callers, including ones on worker threads, all get
        the same instance: ``factory`` runs at most once. If it raises, nothing
        is registered and the error propagates.

        Args:
            factory: Builds the instance when none is set

        Returns:
            The registered instance
        """
        instance = cls._instance
        if instance is not None:
            return instance
        with cls._create_lock:
            instance = cls._instance
            if instance is None:
                instance = factory()
                cls.set(instance)
            return instance

    @classmethod
    def set(cls, instance: ProxyInstance | None) -> None:
        """Set the instance for the proxy.

        Args:
            instance: The instance to set, or None to clear

        Raises:
            TypeError: If ``instance`` is a class, or lacks the methods of the
                proxy's type (a ``BaseCacheBackend`` for ``BackendProxy``, a
                ``CacheManager`` for ``CacheManagerProxy``)
        """
        expected = cls._instance_type
        if (
            instance is not None
            and expected is not None
            and (
                isinstance(instance, type)
                or not all(
                    callable(getattr(instance, name, None))
                    for name in cls._required_methods
                )
            )
        ):
            msg = (
                f"{cls.__name__}.set() takes a {expected.__name__} instance or "
                f"None, not {instance!r}"
            )
            if isinstance(instance, type):
                msg += f"; call the class: {cls.__name__}.set({instance.__name__}())"
            raise TypeError(msg)
        logger.debug(
            "Setting instance to: <%s>",
            instance.__class__.__name__ if instance else "None",
        )
        cls._instance = instance


class BackendProxy(ProxyBase[BaseCacheBackend]):
    """FastAPI CacheX Proxy for backend management."""

    _not_set_error = BackendNotFoundError
    _instance_type = BaseCacheBackend
    # clear_path: abstract on every backend, absent on a CacheManager.
    _required_methods = ("get", "set", "delete", "clear_path")
    _not_set_hint = (
        ": call BackendProxy.set(MemoryBackend()) (or a Redis or Memcached "
        "backend) at startup, or pass backend= where you build it"
    )


def get_backend_or_fallback() -> BaseCacheBackend:
    """Return the configured backend, registering a `MemoryBackend` if none is.

    Used by `@cache`, `CacheBackend` and `AppCache`. Built on
    `BackendProxy.get_or_create`, so concurrent first callers, including ones
    on worker threads, all end up with the same fallback instead of each
    installing its own and overwriting the others.

    Registering the fallback logs a warning. The factory runs under the
    proxy's lock only while no backend is set, so that is once per process
    (again only if something resets the proxy with `BackendProxy.set(None)`).
    """
    return BackendProxy.get_or_create(_memory_fallback)


def _memory_fallback() -> BaseCacheBackend:
    logger.warning(
        "No cache backend configured; registering an in-process MemoryBackend. "
        "Its cache is per process: under multiple workers, invalidation reaches "
        "only one worker and the others keep serving stale entries. It also has "
        "no size limit: every distinct query string of a cached route adds an "
        "entry until it expires. Call BackendProxy.set(...) at startup to "
        "configure a shared backend, or "
        "BackendProxy.set(MemoryBackend(max_entries=...)) to keep the in-memory "
        "cache, bounded and without this warning."
    )
    return MemoryBackend()
