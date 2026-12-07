"""`@cache(key_params=...)`: keys on the query parameters a route declares (#695)."""

import datetime as dt
import inspect
import logging
import warnings
from collections import deque
from collections.abc import Sequence
from decimal import Decimal
from enum import Enum
from types import SimpleNamespace
from typing import TYPE_CHECKING
from typing import Annotated
from typing import Any
from typing import Literal
from uuid import UUID

import pytest
from fastapi import APIRouter
from fastapi import Depends
from fastapi import FastAPI
from fastapi import Header
from fastapi import Query
from fastapi import Request
from fastapi.security import APIKeyQuery
from fastapi.testclient import TestClient
from pydantic import AfterValidator
from pydantic import AliasChoices
from pydantic import AliasPath
from pydantic import BaseModel
from pydantic import ByteSize
from pydantic import ConfigDict
from pydantic import Field
from pydantic import Json
from pydantic import StringConstraints
from pydantic import TypeAdapter
from typing_extensions import TypeAliasType

from fastapi_cachex import BackendProxy
from fastapi_cachex import cache
from fastapi_cachex import invalidate_path
from fastapi_cachex._key_params import _adapter
from fastapi_cachex._key_params import _alias_names
from fastapi_cachex._key_params import _canonical
from fastapi_cachex._key_params import _is_model
from fastapi_cachex._key_params import _is_sequence
from fastapi_cachex._key_params import _Param
from fastapi_cachex._key_params import _route_plan
from fastapi_cachex._key_params import _same
from fastapi_cachex._key_params import _text
from fastapi_cachex._key_params import _texts
from fastapi_cachex.backends import MemoryBackend
from fastapi_cachex.exceptions import CacheXError

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable


class _Size(int):
    pass


_StrOrInt = TypeAliasType("_StrOrInt", Literal["1"] | int)


class _LooseColor(Enum):
    RED = "red"

    @classmethod
    def _missing_(cls, value: object) -> Any:
        return cls.RED if str(value).lower() == "red" else None


@pytest.fixture
def backend() -> MemoryBackend:
    backend = MemoryBackend()
    BackendProxy.set(backend)
    return backend


def _queries(backend: MemoryBackend) -> list[str]:
    """The query part of every stored key, sorted."""
    return sorted(key.split("|")[5] for key in backend.cache)


def _items_app(calls: list[int], **options: Any) -> FastAPI:
    app = FastAPI()

    @app.get("/items")
    @cache(ttl=60, **options)
    async def items(
        category: Annotated[str, Query(pattern=r"^[a-z]+$")] = "all", page: int = 1
    ) -> dict[str, Any]:
        calls.append(1)
        return {"category": category, "page": page}

    return app


# --- arguments ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"key_params": "page"}, "for one parameter, pass \\['page'\\]"),
        ({"key_params": 3}, "got int"),
        ({"key_params": ["page", ""]}, "non-empty strings"),
        ({"key_params": ["page", 1]}, "non-empty strings"),
        ({"key_params": "auto", "key_builder": lambda r: "k"}, "default key builder"),
        ({"key_params": "query", "key_builder": lambda r: "k"}, "default key builder"),
        ({"key_params": "auto", "sort_query": True}, 'key_params="query"'),
        ({"key_params": ["page"], "sort_query": False}, 'key_params="query"'),
    ],
)
def test_invalid_arguments_are_rejected_when_applied(
    options: dict[str, Any], message: str
) -> None:
    with pytest.raises(CacheXError, match=message):
        cache(ttl=60, **options)(lambda: None)


def test_query_takes_sort_query(backend: MemoryBackend) -> None:
    calls: list[int] = []
    client = TestClient(_items_app(calls, key_params="query", sort_query=False))

    client.get("/items?page=2&category=a")
    client.get("/items?category=a&page=2")

    assert len(calls) == 2


# --- "auto" ------------------------------------------------------------------


def test_undeclared_repeated_and_respelled_parameters_share_an_entry(
    backend: MemoryBackend,
) -> None:
    calls: list[int] = []
    client = TestClient(_items_app(calls, key_params="auto"))

    for query in (
        "page=4&category=books",
        "category=books&page=4&_=1",
        "category=books&page=4&_=2",
        "category=nope1&category=books&page=04",
        "category=books&page=0004",
    ):
        assert client.get(f"/items?{query}").json() == {"category": "books", "page": 4}

    assert len(calls) == 1
    assert _queries(backend) == ["category=books&page=4"]


def test_a_clean_request_gets_the_key_it_gets_without_key_params(
    backend: MemoryBackend,
) -> None:
    calls: list[int] = []
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        TestClient(_items_app(calls)).get("/items?page=4&category=books")
    plain = sorted(backend.cache)
    backend.cache.clear()

    TestClient(_items_app(calls, key_params="auto")).get("/items?page=4&category=books")

    assert sorted(backend.cache) == plain


def test_parameters_are_sorted_by_name_not_by_declaration(
    backend: MemoryBackend,
) -> None:
    app = FastAPI()

    @app.get("/o")
    @cache(ttl=60, key_params="auto")
    async def o(zeta: int = 0, alpha: int = 0) -> int:
        return zeta + alpha

    TestClient(app).get("/o?zeta=1&alpha=2")

    assert _queries(backend) == ["alpha=2&zeta=1"]


def test_an_optional_list_keys_on_every_value_in_order(backend: MemoryBackend) -> None:
    calls: list[int] = []
    app = FastAPI()

    @app.get("/t")
    @cache(ttl=60, key_params="auto")
    async def t(tags: Annotated[list[int] | None, Query()] = None) -> list[int]:
        calls.append(1)
        return tags or []

    client = TestClient(app)
    client.get("/t?tags=2&tags=01")
    client.get("/t?tags=02&tags=1&x=1")
    client.get("/t?tags=1&tags=2")

    assert len(calls) == 2
    assert _queries(backend) == ["tags=1&tags=2", "tags=2&tags=1"]


@pytest.mark.parametrize(
    ("annotation", "spellings"),
    [
        (float, ["1", "1.5", "1e3"]),
        (bool, ["true", "1", "True", "yes"]),
        (dt.datetime, ["2026-01-02T03:04:05Z", "2026-01-02T03:04:05.000+00:00"]),
        (Decimal, ["1", "1.50"]),
        (UUID, ["00000000-0000-0000-0000-00000000000A"]),
        (set[int], ["3", "1"]),
        (Annotated[str, StringConstraints(to_lower=True)], ["Ab"]),
        (_LooseColor, ["RED"]),
        (ByteSize, ["1KB"]),
    ],
    ids=[
        "float",
        "bool",
        "datetime",
        "Decimal",
        "UUID",
        "set",
        "lowercasing str",
        "case-insensitive Enum",
        "int subclass",
    ],
)
def test_natural_spellings_keep_the_key_they_have_without_key_params(
    backend: MemoryBackend, annotation: Any, spellings: list[str]
) -> None:
    """So an `invalidate_path()` that mirrors the client's spelling still matches."""
    sent = spellings if annotation == set[int] else spellings[-1:]
    keys = []
    for key_params in ("query", "auto"):
        app, _ = _echo_app(q=Annotated[annotation, Query()], key_params=key_params)
        assert TestClient(app).get("/e", params={"q": sent}).status_code == 200
        keys.append(sorted(backend.cache))
        backend.cache.clear()

    assert keys[0]
    assert keys[0] == keys[1]


def test_parameters_not_sent_are_left_out(backend: MemoryBackend) -> None:
    calls: list[int] = []
    client = TestClient(_items_app(calls, key_params="auto"))

    client.get("/items?x=1")
    client.get("/items?page=1")

    assert _queries(backend) == ["", "page=1"]


def test_a_request_failing_validation_is_not_stored(backend: MemoryBackend) -> None:
    calls: list[int] = []
    client = TestClient(_items_app(calls, key_params="auto"))

    assert client.get("/items?category=BAD").status_code == 422
    assert client.get("/items?page=x").status_code == 422
    assert backend.cache == {}


def test_head_reads_the_entry_of_the_get(backend: MemoryBackend) -> None:
    calls: list[int] = []
    app = FastAPI()

    @app.api_route("/items", methods=["GET", "HEAD"])
    @cache(ttl=60, key_params="auto", debug_header=True)
    async def items(page: int = 1) -> dict[str, int]:
        calls.append(1)
        return {"page": page}

    client = TestClient(app)
    client.get("/items?page=4")

    assert client.head("/items?page=04&x=1").headers["X-Cache"] == "HIT"
    assert len(calls) == 1


def test_a_long_value_is_hashed(backend: MemoryBackend) -> None:
    calls: list[int] = []
    app = FastAPI()

    @app.get("/s")
    @cache(ttl=60, key_params="auto")
    async def search(q: str) -> dict[str, int]:
        calls.append(1)
        return {"n": len(q)}

    TestClient(app).get(f"/s?q={'a' * 300}&x=1")

    [query] = _queries(backend)
    assert query.startswith("sha256:")


def test_alias_is_keyed_under_the_name_sent(backend: MemoryBackend) -> None:
    calls: list[int] = []
    app = FastAPI()

    @app.get("/p")
    @cache(ttl=60, key_params="auto")
    async def page(size: Annotated[int, Query(alias="per_page")] = 10) -> int:
        calls.append(1)
        return size

    client = TestClient(app)
    client.get("/p?per_page=05&size=7")
    client.get("/p?per_page=5")

    assert len(calls) == 1
    assert _queries(backend) == ["per_page=5"]


def test_header_parameters_are_left_to_vary(backend: MemoryBackend) -> None:
    calls: list[int] = []
    app = FastAPI()

    @app.get("/h")
    @cache(ttl=60, key_params="auto")
    async def h(x_mode: Annotated[str, Header()] = "a") -> str:
        calls.append(1)
        return x_mode

    client = TestClient(app)
    client.get("/h", headers={"X-Mode": "a"})
    client.get("/h", headers={"X-Mode": "b"})

    assert len(calls) == 1


# --- where the parameters are declared ---------------------------------------


def _q_dep(q: int = 0) -> int:
    return q


def _outer_dep(inner: Annotated[int, Depends(_q_dep)]) -> int:
    return inner


_Q = Depends(_q_dep)


def _app_with(
    calls: list[int],
    handler: str = "plain",
    *,
    app: tuple[Any, ...] = (),
    router: tuple[Any, ...] | None = None,
    include: tuple[Any, ...] = (),
    route: tuple[Any, ...] = (),
) -> FastAPI:
    """An app whose ``/items`` reads ``q`` only where the arguments put it.

    ``router`` (its ``dependencies``) puts the route on an included router,
    which ``include`` gives ``include_router(dependencies=...)``.
    """

    async def plain() -> int:
        calls.append(1)
        return len(calls)

    async def with_q(q: int = 0) -> int:
        calls.append(1)
        return len(calls)

    async def with_dep(q: Annotated[int, Depends(_q_dep)]) -> int:
        calls.append(1)
        return len(calls)

    handlers: dict[str, Callable[..., Awaitable[int]]] = {
        "plain": plain,
        "q": with_q,
        "dep": with_dep,
    }
    endpoint = cache(ttl=60, key_params="auto")(handlers[handler])
    application = FastAPI(dependencies=list(app))
    if router is None:
        application.get("/items", dependencies=list(route))(endpoint)
    else:
        included = APIRouter(dependencies=list(router))
        included.get("/items", dependencies=list(route))(endpoint)
        application.include_router(included, dependencies=list(include))
    return application


@pytest.mark.parametrize(
    "where",
    [
        pytest.param({"handler": "q"}, id="handler"),
        pytest.param({"handler": "dep"}, id="handler dependency"),
        pytest.param({"route": (_Q,)}, id="route dependencies"),
        pytest.param({"route": (Depends(_outer_dep),)}, id="nested dependency"),
        pytest.param({"router": (_Q,)}, id="router dependencies"),
        pytest.param({"app": (_Q,)}, id="app dependencies"),
        pytest.param({"app": (_Q,), "router": ()}, id="app dependencies via router"),
        pytest.param(
            {"router": (), "include": (_Q,)}, id="include_router dependencies"
        ),
    ],
)
def test_parameters_are_found_wherever_they_are_declared(
    backend: MemoryBackend, where: dict[str, Any]
) -> None:
    calls: list[int] = []
    client = TestClient(_app_with(calls, **where))

    client.get("/items?q=1")
    client.get("/items?q=2")
    client.get("/items?q=01&junk=x")

    assert len(calls) == 2
    assert _queries(backend) == ["q=1", "q=2"]


def test_an_api_key_in_the_query_tells_callers_apart(backend: MemoryBackend) -> None:
    calls: list[int] = []
    app = FastAPI()
    api_key = APIKeyQuery(name="api_key")

    @app.get("/me", dependencies=[Depends(api_key)])
    @cache(ttl=60, key_params="auto")
    async def me() -> int:
        calls.append(1)
        return len(calls)

    client = TestClient(app)
    client.get("/me?api_key=alice")
    client.get("/me?api_key=bob")
    client.get("/me?api_key=alice&x=1")

    assert len(calls) == 2


class _Filters(BaseModel):
    tag: str = "x"


def _model_app(calls: list[int], **options: Any) -> FastAPI:
    app = FastAPI()

    @app.get("/f")
    @cache(ttl=60, **options)
    async def f(filters: Annotated[_Filters, Query()]) -> str:
        calls.append(1)
        return filters.tag

    return app


def test_a_query_model_falls_back_to_the_whole_query(
    backend: MemoryBackend, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[int] = []
    client = TestClient(_model_app(calls, key_params="auto"))

    with caplog.at_level(logging.WARNING, logger="fastapi_cachex.cache"):
        client.get("/f?tag=a&x=1")
        client.get("/f?tag=a&x=2")

    assert len(calls) == 2
    warned = [r for r in caplog.records if "cannot key on" in r.getMessage()]
    assert len(warned) == 1
    assert "'filters'" in warned[0].getMessage()


def test_a_list_can_key_on_a_query_model(backend: MemoryBackend) -> None:
    calls: list[int] = []
    client = TestClient(_model_app(calls, key_params=["tag"]))

    client.get("/f?tag=a&x=1")
    client.get("/f?tag=a&x=2")

    assert len(calls) == 1
    assert _queries(backend) == ["tag=a"]


# --- requests the handler tells apart never share an entry ---


def _echo_app(
    key_params: str = "auto", **handler_params: Any
) -> tuple[FastAPI, list[int]]:
    """A route whose single query parameter is declared as given."""
    calls: list[int] = []
    app = FastAPI()
    [(name, annotation)] = handler_params.items()

    async def echo(**kwargs: Any) -> Any:
        calls.append(1)
        return kwargs[name]

    echo.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        [inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, annotation=annotation)]
    )
    app.get("/e")(cache(ttl=60, key_params=key_params)(echo))
    return app, calls


@pytest.mark.parametrize(
    ("annotation", "first", "second"),
    [
        (Annotated[deque[int], Query()], "q=1&q=2", "q=2"),
        (Annotated[list[str] | int, Query()], "q=a&q=b", "q=b"),
        (
            Annotated[str, Query(validation_alias=AliasChoices("q", "query"))],
            "query=x",
            "query=y",
        ),
        (
            Annotated[str, Query(validation_alias=AliasChoices("q", "query"))],
            "query=y",
            "query=x&q=1",
        ),
    ],
    ids=["deque", "union with a list", "AliasChoices", "AliasChoices both sent"],
)
def test_requests_the_handler_tells_apart_get_their_own_entries(
    backend: MemoryBackend, annotation: Any, first: str, second: str
) -> None:
    _assert_apart(annotation, first, second)


class _Flag(Enum):
    ON = "true"


class _MixedEnum(Enum):
    ONE = 1
    TEXT = "1"


@pytest.mark.parametrize(
    ("annotation", "first", "second"),
    [
        (Literal["1"] | int, "q=1", "q=01"),
        (_Flag | bool, "q=true", "q=1"),
        (Annotated[list[Literal["1"] | int], Query()], "q=1", "q=01"),
        (Annotated[_StrOrInt, Query()], "q=1", "q=01"),
        (Json[Any], 'q="1"', "q=1"),  # type: ignore[misc]
    ],
    ids=["Literal or int", "Enum or bool", "list of a union", "type alias", "Json"],
)
def test_values_of_different_types_never_share_a_key(
    backend: MemoryBackend, annotation: Any, first: str, second: str
) -> None:
    _assert_apart(annotation, first, second)


def _assert_apart(annotation: Any, first: str, second: str) -> None:
    """Two requests whose handler answers differ get two entries."""
    app, calls = _echo_app(q=annotation)
    client = TestClient(app)

    one, two = client.get(f"/e?{first}"), client.get(f"/e?{second}")

    if one.status_code == 422 and "query=" in first:
        pytest.skip("this FastAPI release does not read AliasChoices")
    assert one.status_code == two.status_code == 200
    assert len(calls) == 2
    assert one.json() != two.json()


def _int_page(page: int = 1) -> int:
    return page


def _raw_page(page: str = "1") -> str:
    return page


def _all_pages(page: Annotated[list[str], Query()] = []) -> list[str]:  # noqa: B006
    return page


@pytest.mark.parametrize(
    ("dependency", "first", "second"),
    [
        (_raw_page, "page=04", "page=4"),
        (_all_pages, "page=1&page=2", "page=2"),
    ],
    ids=["str in a dependency", "list in a dependency"],
)
def test_a_name_declared_twice_differently_is_keyed_as_sent(
    backend: MemoryBackend, dependency: Any, first: str, second: str
) -> None:
    calls: list[int] = []
    app = FastAPI()

    @app.get("/d")
    @cache(ttl=60, key_params="auto")
    async def d(raw: Annotated[Any, Depends(dependency)], page: int = 1) -> Any:
        calls.append(1)
        return {"page": page, "raw": raw}

    client = TestClient(app)
    one, two = client.get(f"/d?{first}"), client.get(f"/d?{second}")

    assert len(calls) == 2
    assert one.json() != two.json()


def test_a_name_declared_twice_alike_stays_canonical(backend: MemoryBackend) -> None:
    calls: list[int] = []
    app = FastAPI()

    @app.get("/d")
    @cache(ttl=60, key_params="auto")
    async def d(again: Annotated[int, Depends(_int_page)], page: int = 1) -> int:
        calls.append(1)
        return page + again

    client = TestClient(app)
    client.get("/d?page=04")
    client.get("/d?page=4")

    assert len(calls) == 1


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")
    a: int = 0


def test_a_list_on_a_model_with_extra_fields_keys_on_the_whole_query(
    backend: MemoryBackend,
) -> None:
    calls: list[int] = []
    app = FastAPI()

    @app.get("/m")
    @cache(ttl=60, key_params=["a"])
    async def m(model: Annotated[_Open, Query()]) -> dict[str, Any]:
        calls.append(1)
        return model.model_dump()

    client = TestClient(app)
    one, two = client.get("/m?a=1&z=1"), client.get("/m?a=1&z=2")

    if "z" not in one.json():
        pytest.skip("this FastAPI release does not pass extra query fields")
    assert len(calls) == 2
    assert one.json() != two.json()


def _r_dep(r: int = 0) -> int:
    return r


class _Pathed(BaseModel):
    first: str = Field("", validation_alias=AliasPath("tags", 0))


def test_a_list_on_a_model_with_an_alias_path_keys_on_the_whole_query(
    backend: MemoryBackend,
) -> None:
    calls: list[int] = []
    app = FastAPI()

    @app.get("/m")
    @cache(ttl=60, key_params=["first"])
    async def m(model: Annotated[_Pathed, Query()]) -> str:
        calls.append(1)
        return model.first

    client = TestClient(app)

    assert client.get("/m?tags=a&tags=x").json() == "a"
    assert client.get("/m?tags=b&tags=x").json() == "b"
    assert len(calls) == 2


def test_names_fastapi_does_not_read_are_not_keyed(backend: MemoryBackend) -> None:
    """The name of a parameter read under its ``validation_alias`` is ignored."""
    calls: list[int] = []
    app = FastAPI()

    @app.get("/v")
    @cache(ttl=60, key_params="auto")
    async def v(page: Annotated[int, Query(validation_alias="p")] = 1) -> int:
        calls.append(1)
        return page

    client = TestClient(app)
    for junk in range(3):
        assert client.get(f"/v?page=x{junk}").json() == 1
    assert client.get("/v?p=2").json() == 2

    assert len(calls) == 2


def test_later_alias_choices_are_not_keyed_when_an_earlier_one_is_sent(
    backend: MemoryBackend,
) -> None:
    calls: list[int] = []
    app = FastAPI()

    @app.get("/c")
    @cache(ttl=60, key_params="auto")
    async def c(
        q: Annotated[str, Query(validation_alias=AliasChoices("q", "query"))],
    ) -> str:
        calls.append(1)
        return q

    client = TestClient(app)
    first = client.get("/c?q=1&query=a")
    if first.status_code == 422:
        pytest.skip("this FastAPI release does not read AliasChoices")

    assert first.json() == client.get("/c?q=1&query=b").json() == "1"
    assert len(calls) == 1


def test_overrides_fastapi_does_not_apply_are_not_keyed(backend: MemoryBackend) -> None:
    """A bare router mounted on an app has no overrides provider."""
    calls: list[int] = []
    main, router = FastAPI(), APIRouter()

    def original(p: int = 0) -> int:
        return p

    @router.get("/h")
    @cache(ttl=60, key_params="auto")
    async def h(value: Annotated[int, Depends(original)]) -> int:
        calls.append(1)
        return value

    main.mount("/m", router)
    main.dependency_overrides[original] = _r_dep
    client = TestClient(main)

    assert client.get("/m/h?p=1").json() == 1
    assert client.get("/m/h?p=2").json() == 2
    assert len(calls) == 2


def test_a_list_must_hold_the_parameters_of_overrides(
    backend: MemoryBackend,
) -> None:
    app = FastAPI()

    @app.get("/o")
    @cache(ttl=60, key_params=["page"])
    async def o(value: Annotated[int, Depends(_int_page)]) -> int:
        return value

    app.dependency_overrides[_int_page] = _r_dep

    with pytest.raises(CacheXError, match=r"leaves out 'r'"):
        TestClient(app).get("/o?r=1")


def test_overrides_of_a_mounted_router_are_seen(backend: MemoryBackend) -> None:
    calls: list[int] = []
    main, sub = FastAPI(), FastAPI()

    @sub.get("/h")
    @cache(ttl=60, key_params="auto")
    async def h(value: Annotated[int, Depends(_int_page)]) -> int:
        calls.append(1)
        return value

    sub.dependency_overrides[_int_page] = _r_dep
    main.mount("/m", sub.router)
    client = TestClient(main)

    assert client.get("/m/h?r=1").json() == 1
    assert client.get("/m/h?r=2").json() == 2
    assert len(calls) == 2


def _forgiving_enum() -> Any:
    """An enum named ``E`` that reads ``X`` as its member for ``x``."""

    class E(Enum):
        a = "x"

        @classmethod
        def _missing_(cls, value: object) -> Any:
            return cls.a if value == "X" else None

    return E


def test_declarations_of_lookalike_types_are_told_apart(
    backend: MemoryBackend,
) -> None:
    forgiving, strict = _forgiving_enum(), Enum("E", {"a": "x", "b": "X"})
    assert repr(forgiving) == repr(strict)
    calls: list[int] = []
    app = FastAPI()

    def dep(q: strict) -> str:  # type: ignore[valid-type]
        return q.name  # type: ignore[attr-defined,no-any-return]

    @app.get("/l")
    @cache(ttl=60, key_params="auto")
    async def lookalike(
        seen: Annotated[str, Depends(dep)],
        q: forgiving,  # type: ignore[valid-type]
    ) -> str:
        calls.append(1)
        return seen

    client = TestClient(app)

    assert client.get("/l?q=x").json() == "a"
    assert client.get("/l?q=X").json() == "b"
    assert len(calls) == 2


def test_the_parameters_of_overrides_are_keyed(backend: MemoryBackend) -> None:
    calls: list[int] = []
    app = FastAPI()

    def original() -> int:
        return 0

    @app.get("/o")
    @cache(ttl=60, key_params="auto")
    async def o(value: Annotated[int, Depends(original)]) -> int:
        calls.append(1)
        return value

    app.dependency_overrides[original] = _int_page
    client = TestClient(app)

    assert client.get("/o?page=1").json() == 1
    assert client.get("/o?page=2").json() == 2
    assert client.get("/o?page=2&_=1").json() == 2
    assert len(calls) == 2


def test_overriding_another_dependency_still_drops_undeclared_parameters(
    backend: MemoryBackend,
) -> None:
    """A test replacing, say, the database dependency sees what production does."""
    calls: list[int] = []
    app = FastAPI()

    def get_db() -> str:
        return "production"

    @app.get("/d")
    @cache(ttl=60, key_params="auto")
    async def d(db: Annotated[str, Depends(get_db)], page: int = 1) -> str:
        calls.append(1)
        return f"{db}:{page}"

    app.dependency_overrides[get_db] = lambda: "test"
    client = TestClient(app)

    assert client.get("/d?page=1&_=1").json() == "test:1"
    assert client.get("/d?page=1&_=2").json() == "test:1"
    assert len(calls) == 1


def test_overrides_do_not_hide_the_default_change_warning(
    backend: MemoryBackend,
) -> None:
    app = _items_app([], key_params=None)
    app.dependency_overrides[_int_page] = _raw_page

    with pytest.warns(FutureWarning, match="fastapi-cachex 0.8.0 will key"):
        TestClient(app).get("/items?_=1")


# --- an explicit list --------------------------------------------------------


def test_a_list_must_hold_every_declared_parameter(backend: MemoryBackend) -> None:
    client = TestClient(_items_app([], key_params=["category"]))

    with pytest.raises(CacheXError, match=r"leaves out 'page'"):
        client.get("/items?page=1")


def test_a_listed_undeclared_name_is_keyed_as_sent(backend: MemoryBackend) -> None:
    calls: list[int] = []
    app = FastAPI()

    @app.get("/r")
    @cache(ttl=60, key_params=["page", "raw"])
    async def r(request: Request, page: int = 1) -> str:
        calls.append(1)
        return request.query_params.get("raw", "")

    client = TestClient(app)
    client.get("/r?raw=a&raw=b&page=02&junk=1")
    client.get("/r?raw=a&raw=b&page=2")
    client.get("/r?raw=b&page=2")

    assert len(calls) == 2
    assert _queries(backend) == ["page=2&raw=a&raw=b", "page=2&raw=b"]


# --- values ------------------------------------------------------------------


class _Color(Enum):
    RED = "red"


class _Number(Enum):
    TWO = 2


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (4, "4"),
        (-4, "-4"),
        (_Number.TWO, "2"),
        ("a b", None),
        (_Color.RED, None),
        (_Size(4), None),
        (True, None),
        (1.5, None),
        (Decimal("1.50"), None),
        (UUID(int=1), None),
        (dt.date(2026, 1, 2), None),
        (dt.datetime(2026, 1, 2, 3, 4, tzinfo=dt.UTC), None),
        (None, None),
        (object(), None),
    ],
)
def test_canonical_text(value: object, text: str | None) -> None:
    assert _text(value) == text


def test_lists_are_canonical_in_order_and_sets_keyed_as_sent() -> None:
    as_list = _Param(TypeAdapter(list[int]), multi=True)
    as_set = _Param(TypeAdapter(set[int]), multi=True)

    assert _texts(as_list, ["3", "01", "2"]) == ["3", "1", "2"]
    assert _texts(as_set, ["3", "01", "2"]) == ["3", "01", "2"]


@pytest.mark.parametrize(
    ("param", "texts"),
    [
        (_Param(None, multi=True), ["01", "1"]),
        (_Param(None, multi=False), ["1"]),
        (_Param(TypeAdapter(int), multi=True), ["01", "1"]),
        (_Param(TypeAdapter(list[bytes]), multi=True), ["01", "1"]),
        (_Param(TypeAdapter(bytes), multi=False), ["1"]),
    ],
    ids=[
        "sequence without adapter",
        "scalar without adapter",
        "does not validate",
        "sequence without canonical text",
        "scalar without canonical text",
    ],
)
def test_values_that_cannot_be_canonical_are_keyed_as_sent(
    param: _Param, texts: list[str]
) -> None:
    assert _texts(param, ["01", "1"]) == texts


def test_a_sequence_that_validates_to_a_scalar_is_keyed_as_sent() -> None:
    scalar = TypeAdapter(Annotated[object, AfterValidator(lambda _: "x")])

    assert _texts(_Param(scalar, multi=True), ["a", "b"]) == ["a", "b"]


@pytest.mark.parametrize(
    ("annotation", "sequence"),
    [
        (Annotated[list[int] | None, "meta"], True),
        (set[str], True),
        (int | None, False),
        (int | list[int], True),
        (deque[int], True),
        (Sequence[str], True),
        (bytes, False),
        (str, False),
    ],
)
def test_is_sequence(annotation: object, sequence: bool) -> None:
    assert _is_sequence(annotation) is sequence


def test_a_type_pydantic_cannot_validate_gets_no_adapter() -> None:
    class Opaque:
        pass

    field = SimpleNamespace(field_info=SimpleNamespace(annotation=Opaque))

    assert _adapter(field) is None


def test_alias_names() -> None:
    assert _alias_names("a", None) == ("a",)
    assert _alias_names("a", "b") == ("b",)
    assert _alias_names("a", AliasChoices("b", "a", "c")) == ("b", "a", "c")
    assert _alias_names("a", AliasPath("b", 0)) is None
    assert _alias_names("a", AliasChoices("b", AliasPath("c"))) is None


def test_an_alias_path_falls_back() -> None:
    info = SimpleNamespace(annotation=str, validation_alias=AliasPath("x", 0))
    field = SimpleNamespace(name="q", alias="q", field_info=info)
    dependant = SimpleNamespace(call=None, query_params=[field], dependencies=[])

    plan = _route_plan(SimpleNamespace(dependant=dependant))

    assert plan.fallback == "the AliasPath of 'q'"
    assert plan.params == {}


@pytest.mark.parametrize(
    ("annotation", "canonical"),
    [
        (int, True),
        (int | None, True),
        (Annotated[int, "meta"], True),
        (Literal[1, 2], True),
        (_Number, True),
        (list[int], True),
        (tuple[int, ...], True),
        (Sequence[_Number], True),
        (str, False),
        (bool, False),
        (_Size, False),
        (Literal["1", 1], False),
        (Literal[True, 1], False),
        (_Color, False),
        (int | str, False),
        (set[int], False),
        (tuple[int, int], False),
        (TypeAliasType("Alias", int), False),
    ],
)
def test_canonical(annotation: object, canonical: bool) -> None:
    assert _canonical(annotation) is canonical


def test_a_signature_whose_comparison_raises_is_not_the_same() -> None:
    class Grumpy:
        def __eq__(self, other: object) -> bool:
            raise TypeError

        __hash__ = object.__hash__

    assert not _same((int, (Grumpy(),)), (int, (Grumpy(),)))
    assert _same((int, ()), (int, ()))


def test_is_model_sees_through_annotated() -> None:
    assert _is_model(Annotated[_Filters | None, "meta"])
    assert not _is_model(Annotated[int, "meta"])


def test_a_route_without_a_dependant_falls_back() -> None:
    assert _route_plan(object()).fallback is not None


# --- invalidation ------------------------------------------------------------


async def test_invalidate_path_drops_the_entry_of_a_messy_request(
    backend: MemoryBackend,
) -> None:
    calls: list[int] = []
    app = _items_app(calls, key_params="auto")

    @app.post("/items")
    async def change(request: Request) -> bool:
        return await invalidate_path(
            request, "/items", query={"category": "books", "page": 4}
        )

    client = TestClient(app)
    client.get("/items?page=04&category=books&_=1")

    assert client.post("/items").json() is True
    assert backend.cache == {}


# --- the 0.8.0 default (#697) ------------------------------------------------


def test_default_route_warns_once_about_undeclared_parameters(
    backend: MemoryBackend,
) -> None:
    client = TestClient(_items_app([]))

    with pytest.warns(FutureWarning, match=r"/items was sent '_', 'x'") as record:
        client.get("/items?page=1&_=1&x=2")
        client.get("/items?page=1&_=3")

    assert len(record) == 1
    assert 'key_params="query"' in str(record[0].message)
    # The current key still holds them.
    assert _queries(backend) == ["_=1&page=1&x=2", "_=3&page=1"]


@pytest.mark.parametrize(
    "options",
    [
        {"key_params": "query"},
        {"key_params": "auto"},
        {"sort_query": True},
        {"key_builder": lambda request: "k"},
    ],
    ids=["query", "auto", "sort_query", "key_builder"],
)
def test_an_explicit_choice_does_not_warn(
    backend: MemoryBackend, options: dict[str, Any]
) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        TestClient(_items_app([], **options)).get("/items?page=1&_=1")


def test_clean_requests_do_not_warn(backend: MemoryBackend) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        client = TestClient(_items_app([]))
        client.get("/items")
        client.get("/items?page=02&category=books")


def test_a_route_that_would_fall_back_does_not_warn(backend: MemoryBackend) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        TestClient(_model_app([])).get("/f?tag=a&x=1")


def test_the_warning_cuts_long_names(backend: MemoryBackend) -> None:
    with pytest.warns(FutureWarning) as record:
        TestClient(_items_app([])).get(f"/items?{'n' * 500}=1")

    assert "'" + "n" * 40 + "...'" in str(record[0].message)
    assert "n" * 41 not in str(record[0].message)


def test_one_handler_warns_once_per_route(backend: MemoryBackend) -> None:
    app = FastAPI()

    async def handler() -> int:
        return 1

    cached = cache(ttl=60)(handler)
    app.get("/a")(cached)
    app.get("/b")(cached)
    client = TestClient(app)

    with pytest.warns(FutureWarning) as record:
        client.get("/a?x=1")
        client.get("/a?y=1")
        client.get("/b?x=1")

    assert [str(w.message).split(" was sent")[0][-2:] for w in record] == ["/a", "/b"]


def test_the_warning_names_at_most_five_parameters(backend: MemoryBackend) -> None:
    query = "&".join(f"p{i}=1" for i in range(7))

    with pytest.warns(FutureWarning, match=r"'p4' and 2 more") as record:
        TestClient(_items_app([])).get(f"/items?{query}")

    assert "'p5'" not in str(record[0].message)


def test_the_warning_shows_the_template_not_the_path(backend: MemoryBackend) -> None:
    app = FastAPI()

    @app.get("/u/{user_id}")
    @cache(ttl=60)
    async def u(user_id: int) -> int:
        return user_id

    with pytest.warns(FutureWarning, match=r"/u/\{user_id\} was sent"):
        TestClient(app).get("/u/7?x=1")
