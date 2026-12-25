"""FastAPI-CacheX: A powerful and flexible caching extension for FastAPI."""

import logging
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version

from ._vary import VaryNormaliser as VaryNormaliser
from ._vary import set_vary_secret as set_vary_secret
from .cache import build_cache_key as build_cache_key
from .cache import cache as cache
from .cache import default_key_builder as default_key_builder
from .cache import invalidate as invalidate
from .cache import invalidate_path as invalidate_path
from .cache import invalidate_tags as invalidate_tags
from .cache_key import CacheKey as CacheKey
from .cached import CachedFunction as CachedFunction
from .cached import cached as cached
from .dependencies import AppCache as AppCache
from .dependencies import CacheBackend as CacheBackend
from .dependencies import get_app_cache as get_app_cache
from .dependencies import get_cache_backend as get_cache_backend
from .events import CacheEvent as CacheEvent
from .events import CacheReason as CacheReason
from .events import set_event_handler as set_event_handler
from .exceptions import BackendNotFoundError as BackendNotFoundError
from .exceptions import BackendUnavailableError as BackendUnavailableError
from .exceptions import CacheXError as CacheXError
from .exceptions import InvalidTTLError as InvalidTTLError
from .exceptions import LockTimeoutError as LockTimeoutError
from .exceptions import ProxyNotSetError as ProxyNotSetError
from .exceptions import RequestNotFoundError as RequestNotFoundError
from .exceptions import TTLTypeError as TTLTypeError
from .exceptions import TTLValueError as TTLValueError
from .exceptions import ValueTooLargeError as ValueTooLargeError
from .lock import CacheLock as CacheLock
from .manager import CacheManager as CacheManager
from .manager_proxy import CacheManagerProxy as CacheManagerProxy
from .proxy import BackendProxy as BackendProxy
from .routes import add_routes as add_routes
from .switch import is_enabled as is_enabled
from .switch import set_enabled as set_enabled
from .types import CacheKeyBuilder as CacheKeyBuilder


def _read_version() -> str:
    """Return the installed distribution's version.

    Importing from a source tree that was never installed leaves no metadata to
    read; reporting a development version there is part of the contract, so this
    lives in a function the tests can drive rather than behind a coverage pragma.
    """
    try:
        return version("fastapi-cachex")
    except PackageNotFoundError:
        return "0.0.0.dev0"


__version__ = _read_version()

# After the imports above on purpose: `switch` warns at import when the
# environment turns caching off, and that line must reach stderr in an
# application that has not configured logging (a test covers it).
_package_logger = logging.getLogger("fastapi_cachex")
_package_logger.addHandler(
    logging.NullHandler()
)  # Attach a NullHandler to avoid "No handler found" warnings in user applications.

__all__ = [
    "AppCache",
    "BackendNotFoundError",
    "BackendProxy",
    "BackendUnavailableError",
    "CacheBackend",
    "CacheEvent",
    "CacheKey",
    "CacheKeyBuilder",
    "CacheLock",
    "CacheManager",
    "CacheManagerProxy",
    "CacheReason",
    "CacheXError",
    "CachedFunction",
    "InvalidTTLError",
    "LockTimeoutError",
    "ProxyNotSetError",
    "RequestNotFoundError",
    "TTLTypeError",
    "TTLValueError",
    "ValueTooLargeError",
    "VaryNormaliser",
    "__version__",
    "add_routes",
    "build_cache_key",
    "cache",
    "cached",
    "default_key_builder",
    "get_app_cache",
    "get_cache_backend",
    "invalidate",
    "invalidate_path",
    "invalidate_tags",
    "is_enabled",
    "set_enabled",
    "set_event_handler",
    "set_vary_secret",
]
