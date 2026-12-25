"""`@cache` warns once about an input the default key leaves out (#657).

A ``Header()`` parameter, a body on a GET, or a user that
``AuthenticationMiddleware`` authenticated: callers who differ in one share an
entry. The warning changes neither what is stored nor what is served.
"""

import logging
from typing import Annotated

import pytest
from fastapi import APIRouter
from fastapi import Body
from fastapi import Depends
from fastapi import FastAPI
from fastapi import Header
from fastapi import Request
from fastapi import Response
from fastapi.security import APIKeyHeader
from fastapi.testclient import TestClient
from pydantic import AliasChoices
from pydantic import BaseModel
from pydantic import Field
from starlette.authentication import AuthCredentials
from starlette.authentication import AuthenticationBackend
from starlette.authentication import BaseUser
from starlette.authentication import SimpleUser
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection

from fastapi_cachex import cache
from fastapi_cachex import default_key_builder
from fastapi_cachex import set_enabled

_LOGGER = "fastapi_cachex.cache"


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _LOGGER]


def _header_app(**cache_kwargs: object) -> TestClient:
    app = FastAPI()

    async def tenant(x_tenant_id: Annotated[str | None, Header()] = None) -> str:
        return str(x_tenant_id)

    @app.get("/items/{item_id}")
    @cache(**{"ttl": 60, "debug_header": True, **cache_kwargs})  # type: ignore[arg-type]
    async def item(item_id: int, tenant: Annotated[str, Depends(tenant)]) -> str:
        return tenant

    return TestClient(app)


def test_a_header_in_a_nested_dependency_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _header_app()

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        for item_id in range(3):
            client.get(f"/items/{item_id}", headers={"X-Tenant-ID": "secret-tenant"})
        # Unchanged: the entry is shared, which is what the warning is about.
        shared = client.get("/items/0", headers={"X-Tenant-ID": "other"})

    assert (shared.json(), shared.headers["X-Cache"]) == ("secret-tenant", "HIT")
    [warning] = _warnings(caplog)
    assert "route '/items/{item_id}'" in warning
    assert "the x-tenant-id header" in warning
    assert "secret-tenant" not in caplog.text


@pytest.mark.parametrize(
    "cache_kwargs",
    [
        {"vary": ["X-Tenant-Id"]},
        {"vary": {"x-tenant-id": str.lower}},
        {"key_builder": default_key_builder},
        {"private": True},
        {"no_store": True, "ttl": None},
        {"ttl": None},
        # The handler runs for every request, so nothing is shared.
        {"no_cache": True},
    ],
    ids=lambda kwargs: next(iter(kwargs)),
)
def test_a_route_that_keys_or_does_not_share_it_is_silent(
    cache_kwargs: dict[str, object], caplog: pytest.LogCaptureFixture
) -> None:
    client = _header_app(**cache_kwargs)

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        client.get("/items/1", headers={"X-Tenant-ID": "a"})

    assert _warnings(caplog) == []


def test_a_request_that_does_not_use_the_backend_is_silent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _header_app()
    set_enabled(False)
    try:
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            client.get("/items/1")
    finally:
        set_enabled(True)
    assert _warnings(caplog) == []

    # Bypassed for its credential: only the bypass is warned about.
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        client.get("/items/1", headers={"Authorization": "Bearer a"})
    [warning] = _warnings(caplog)
    assert "bypassed the shared backend" in warning


class _Headers(BaseModel):
    x_plain: str | None = None
    x_alias: str | None = Field(None, alias="X_Alias")
    x_choice: str | None = Field(
        None, validation_alias=AliasChoices("X-One", "X-Other")
    )


def test_headers_are_named_as_fastapi_reads_them(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = FastAPI()

    @app.get("/r")
    @cache(ttl=60)
    async def r(
        accept_language: Annotated[str | None, Header()] = None,
        kept: Annotated[str | None, Header(alias="X-Alias")] = None,
        read_as: Annotated[str | None, Header(validation_alias="X-Read")] = None,
        raw_name: Annotated[str | None, Header(convert_underscores=False)] = None,
    ) -> None:
        return None

    @app.get("/model")
    @cache(ttl=60)
    async def model(headers: Annotated[_Headers, Header()]) -> None:
        return None

    @app.get("/raw-model")
    @cache(ttl=60)
    async def raw_model(
        headers: Annotated[_Headers | None, Header(convert_underscores=False)] = None,
    ) -> None:
        return None

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        for path in ("/r", "/model", "/raw-model"):
            TestClient(app).get(path)

    named = [
        (w.split("route '")[1].split("'")[0], w.split("differ in the ")[1].split()[0])
        for w in _warnings(caplog)
    ]
    assert named == [
        ("/r", "accept-language"),
        ("/r", "x-alias"),
        ("/r", "x-read"),
        ("/r", "raw_name"),
        ("/model", "x-plain"),
        ("/model", "x_alias"),
        ("/model", "x-one"),
        ("/model", "x-other"),
        ("/raw-model", "x_plain"),
        ("/raw-model", "x_alias"),
        ("/raw-model", "x-one"),
        ("/raw-model", "x-other"),
    ]


def test_headers_the_cache_handles_are_left_out(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = FastAPI()
    # Also read by an `APIKeyHeader`, so a credential that is bypassed already.
    client_key = APIKeyHeader(name="X-Client", auto_error=False)

    @app.get("/r")
    @cache(ttl=60)
    async def r(
        key: Annotated[str | None, Depends(client_key)],
        host: Annotated[str | None, Header()] = None,
        authorization: Annotated[str | None, Header()] = None,
        if_none_match: Annotated[str | None, Header()] = None,
        cache_control: Annotated[str | None, Header()] = None,
        x_client: Annotated[str | None, Header()] = None,
    ) -> None:
        return None

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        TestClient(app).get("/r")

    assert _warnings(caplog) == []


def test_public_answers_for_the_caller_and_not_for_the_variant(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`public=True` silences a credential, as it does for an `APIKeyHeader`."""
    app = FastAPI()

    @app.get("/r")
    @cache(ttl=60, public=True)
    async def r(
        x_api_key: Annotated[str | None, Header()] = None,
        accept_language: Annotated[str | None, Header()] = None,
    ) -> None:
        return None

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        TestClient(app).get("/r")

    [warning] = _warnings(caplog)
    assert "accept-language" in warning


def test_a_header_read_by_a_router_dependency_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def gate(x_gate: Annotated[str | None, Header()] = None) -> None:
        return None

    router = APIRouter(dependencies=[Depends(gate)])

    @router.get("/r")
    @cache(ttl=60)
    async def r() -> None:
        return None

    app = FastAPI()
    app.include_router(router)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        TestClient(app).get("/r")

    [warning] = _warnings(caplog)
    assert "x-gate" in warning


def test_only_a_declared_body_warns(caplog: pytest.LogCaptureFixture) -> None:
    app = FastAPI()

    @app.get("/plain")
    @cache(ttl=60)
    async def plain() -> None:
        return None

    @app.get("/search")
    @cache(ttl=60)
    async def search(q: Annotated[str | None, Body(embed=True)] = None) -> None:
        return None

    client = TestClient(app)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        # A client must not be able to cause the warning.
        client.request("GET", "/plain", json={"q": "a"})
        assert _warnings(caplog) == []
        for _ in range(2):
            client.request("GET", "/search", json={"q": "a"})

    [warning] = _warnings(caplog)
    assert "route '/search'" in warning
    assert "the request body" in warning


class _RaisingUser(BaseUser):
    @property
    def is_authenticated(self) -> bool:
        raise RuntimeError


class _Auth(AuthenticationBackend):
    """Knows the caller by a header or cookie that no dependency reads."""

    async def authenticate(
        self, conn: HTTPConnection
    ) -> tuple[AuthCredentials, BaseUser] | None:
        name = conn.cookies.get("sid") or conn.headers.get("authorization")
        if name is None:
            return None
        return AuthCredentials(), _RaisingUser() if name == "raise" else SimpleUser(
            name
        )


def _user_app(**cache_kwargs: object) -> TestClient:
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, backend=_Auth())

    @app.get("/me")
    @cache(ttl=60, debug_header=True, **cache_kwargs)  # type: ignore[arg-type]
    async def me(request: Request) -> Response:
        return Response("me")

    return TestClient(app)


def test_an_authenticated_user_warns_and_an_anonymous_one_does_not(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _user_app()

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        client.get("/me")
        assert _warnings(caplog) == []
        for name in ("secret-alice", "bob"):
            client.cookies.set("sid", name)
            assert client.get("/me").headers["X-Cache"] == "HIT"

    [warning] = _warnings(caplog)
    assert "request.user" in warning
    assert "secret-alice" not in caplog.text


@pytest.mark.parametrize(
    ("cache_kwargs", "headers"),
    [
        ({"public": True}, {"Cookie": "sid=alice"}),
        ({"key_builder": default_key_builder}, {"Cookie": "sid=alice"}),
        # The key holds the header the user comes from.
        (
            {"vary": ["Authorization"], "cache_authorized": True},
            {"Authorization": "alice"},
        ),
        # The user is the application's own object; the request goes on.
        ({}, {"Cookie": "sid=raise"}),
    ],
    ids=["public", "key_builder", "vary", "raising-user"],
)
def test_a_user_that_is_keyed_or_shared_on_purpose_is_silent(
    cache_kwargs: dict[str, object],
    headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _user_app(**cache_kwargs)

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        response = client.get("/me", headers=headers)

    assert (response.text, response.headers["X-Cache"]) == ("me", "MISS")
    assert _warnings(caplog) == []
