"""Tests for cache monitoring routes."""

import time

import pytest
from fastapi import FastAPI
from fastapi import Response
from fastapi.testclient import TestClient

from fastapi_cachex import add_routes
from fastapi_cachex import cache
from fastapi_cachex.backends import MemoryBackend
from fastapi_cachex.proxy import BackendProxy
from fastapi_cachex.types import CacheEntry
from fastapi_cachex.types import CacheItem


@pytest.fixture
def app():
    """Create a test FastAPI application."""
    return FastAPI()


@pytest.fixture
def client(app):
    """Create a test client for the FastAPI application."""
    return TestClient(app)


@pytest.fixture
def setup_cache():
    """Setup cache backend before test and cleanup after."""
    backend = MemoryBackend()
    BackendProxy.set(backend)
    backend._ensure_cleanup_started()
    yield backend
    backend.stop_cleanup()
    BackendProxy.set(None)


class TestCachedHitsRoute:
    """Test suite for the /cached-hits route."""

    def test_cached_hits_without_backend(self, app, client):
        """Test /cached-hits returns empty when backend not configured."""
        add_routes(app, dependencies=[])

        response = client.get("/cached-hits")
        assert response.status_code == 200
        data = response.json()
        assert data["entries"] == []
        assert data["total_entries"] == 0
        assert data["valid_entries"] == 0
        assert data["expired_entries"] == 0

    def test_cached_hits_empty_cache(self, app, client, setup_cache):
        """Test /cached-hits returns empty structure when cache is empty."""
        add_routes(app, dependencies=[])

        response = client.get("/cached-hits")
        assert response.status_code == 200
        data = response.json()
        assert data["entries"] == []
        assert data["total_entries"] == 0
        assert data["valid_entries"] == 0
        assert data["unique_routes"] == 0

    def test_cached_hits_with_entries(self, app, client, setup_cache):
        """Test /cached-hits returns cached entries when routes are cached."""
        add_routes(app, dependencies=[])

        @app.get("/api/users")
        @cache(ttl=60)
        async def get_users():
            return Response(
                content=b'[{"id": 1, "name": "Alice"}]',
                media_type="application/json",
            )

        @app.get("/api/products")
        @cache(ttl=60)
        async def get_products():
            return Response(
                content=b'[{"id": 1, "name": "Product A"}]',
                media_type="application/json",
            )

        # Make requests to populate cache
        client.get("/api/users")
        client.get("/api/products")

        # Get cache hits information
        response = client.get("/cached-hits")
        assert response.status_code == 200
        data = response.json()

        assert data["total_entries"] == 2
        assert data["valid_entries"] == 2
        assert data["expired_entries"] == 0
        assert data["unique_routes"] == 2
        assert len(data["entries"]) == 2

        # Check summary
        assert data["summary"]["total_cached_entries"] == 2
        assert data["summary"]["active_entries"] == 2
        # Sorted, each path once.
        assert data["summary"]["cached_paths"] == ["/api/products", "/api/users"]

    @pytest.mark.filterwarnings("ignore:fastapi-cachex 0.8.0 will key:FutureWarning")
    def test_cached_hits_route_structure(self, app, client, setup_cache):
        """Test that cached hit records have correct structure."""
        add_routes(app, dependencies=[])

        @app.get("/api/test")
        @cache(ttl=60)
        async def test_endpoint():
            return {"data": "test"}

        client.get("/api/test?query=value")

        response = client.get("/cached-hits")
        assert response.status_code == 200
        data = response.json()

        assert len(data["entries"]) == 1
        hit = data["entries"][0]

        # Verify structure
        assert "cache_key" in hit
        assert "method" in hit
        assert "host" in hit
        assert "path" in hit
        assert "query_params" in hit
        assert "etag" in hit
        assert "is_expired" in hit
        assert "ttl_remaining" in hit

        # Verify values
        assert hit["scheme"] == "http"
        assert hit["method"] == "GET"
        assert hit["path"] == "/api/test"
        assert hit["query_params"] == "query=value"
        assert hit["is_expired"] is False
        assert hit["ttl_remaining"] is not None
        assert isinstance(hit["ttl_remaining"], float)

    def test_cached_hits_with_prefix(self, app, client, setup_cache):
        """Test /cached-hits route with custom prefix."""
        add_routes(app, prefix="/admin/cache", dependencies=[])

        @app.get("/test")
        @cache(ttl=60)
        async def test_endpoint():
            return {"data": "test"}

        client.get("/test")

        response = client.get("/admin/cache/cached-hits")
        assert response.status_code == 200
        data = response.json()
        assert data["total_entries"] == 1

    def test_cached_hits_multiple_query_variations(self, app, client, setup_cache):
        """Test /cached-hits shows different cache keys for query params."""
        add_routes(app, dependencies=[])

        @app.get("/api/items")  # type: ignore[untyped-decorator]
        @cache(ttl=60)
        async def get_items(item_id: int):
            return {"id": item_id}

        # Make requests with different query params
        client.get("/api/items?item_id=1")
        client.get("/api/items?item_id=2")

        response = client.get("/cached-hits")
        assert response.status_code == 200
        data = response.json()

        assert data["total_entries"] == 2
        assert data["unique_routes"] == 1  # Same path
        assert len(data["entries"]) == 2

        # Check that query params are different
        query_params = {hit["query_params"] for hit in data["entries"]}
        assert "item_id=1" in query_params
        assert "item_id=2" in query_params


class TestCachedRecordsRoute:
    """Test suite for the /cached-records route."""

    def test_cached_records_without_backend(self, app, client):
        """Test /cached-records returns empty when backend not configured."""
        add_routes(app, dependencies=[])

        response = client.get("/cached-records")
        assert response.status_code == 200
        data = response.json()
        assert data["cached_records"] == []
        assert data["total_records"] == 0
        assert data["active_records"] == 0

    def test_cached_records_empty_cache(self, app, client, setup_cache):
        """Test /cached-records returns empty structure when cache is empty."""
        add_routes(app, dependencies=[])

        response = client.get("/cached-records")
        assert response.status_code == 200
        data = response.json()
        assert data["cached_records"] == []
        assert data["total_records"] == 0
        assert data["active_records"] == 0
        assert data["total_cache_size_bytes"] == 0

    def test_cached_records_with_entries(self, app, client, setup_cache):
        """Test /cached-records returns cached entries with content info."""
        add_routes(app, dependencies=[])

        @app.get("/api/users")
        @cache(ttl=60)
        async def get_users():
            return Response(
                content=b'[{"id": 1, "name": "Alice"}]',
                media_type="application/json",
            )

        @app.get("/api/products")
        @cache(ttl=60)
        async def get_products():
            return Response(
                content=b'[{"id": 1, "name": "Product A"}]',
                media_type="application/json",
            )

        # Make requests to populate cache
        client.get("/api/users")
        client.get("/api/products")

        response = client.get("/cached-records")
        assert response.status_code == 200
        data = response.json()

        assert data["total_records"] == 2
        assert data["active_records"] == 2
        assert data["expired_records"] == 0
        assert data["total_cache_size_bytes"] > 0

    def test_cached_records_structure(self, app, client, setup_cache):
        """Test that cached records have correct structure."""
        add_routes(app, dependencies=[])

        @app.get("/api/test")
        @cache(ttl=60)
        async def test_endpoint():
            return {"data": "test"}

        client.get("/api/test")

        response = client.get("/cached-records")
        assert response.status_code == 200
        data = response.json()

        assert len(data["cached_records"]) == 1
        record = data["cached_records"][0]

        # Verify structure
        assert "cache_key" in record
        assert "method" in record
        assert "host" in record
        assert "path" in record
        assert "query_params" in record
        assert "etag" in record
        assert "content_type" in record
        assert "content_size" in record
        assert "is_expired" in record
        assert "ttl_remaining" in record
        assert "content_preview" in record

        # Verify values
        assert record["scheme"] == "http"
        assert record["method"] == "GET"
        assert record["path"] == "/api/test"
        assert record["is_expired"] is False
        assert record["content_size"] > 0
        assert record["content_type"] in ("bytes", "str")

    def test_cached_records_reports_media_type(self, app, client, setup_cache):
        """``media_type`` is the stored response's, ``content_type`` stays "bytes"."""
        add_routes(app, dependencies=[])

        @app.get("/api/json")
        @cache(ttl=60)
        async def json_endpoint():
            return {"data": "test"}

        @app.get("/api/text")
        @cache(ttl=60)
        async def text_endpoint():
            return Response(content=b"hi", media_type="text/plain")

        client.get("/api/json")
        client.get("/api/text")

        records = {
            r["path"]: r for r in client.get("/cached-records").json()["cached_records"]
        }
        assert records["/api/json"]["media_type"] == "application/json"
        assert records["/api/text"]["media_type"] == "text/plain"
        assert {r["content_type"] for r in records.values()} == {"bytes"}

    def test_cached_records_media_type_null_when_unset(self, app, client, setup_cache):
        """An entry stored without a media type reports ``null``."""
        add_routes(app, dependencies=[])
        setup_cache.cache["http:v3|http|GET|h|/raw|"] = CacheItem(
            value=CacheEntry(fingerprint="e", content=b"x"), expiry=None
        )

        (record,) = client.get("/cached-records").json()["cached_records"]
        assert record["media_type"] is None

    def test_cached_records_content_size_calculation(self, app, client, setup_cache):
        """Test that content size is calculated correctly."""
        add_routes(app, dependencies=[])

        @app.get("/api/small")
        @cache(ttl=60)
        async def small_endpoint():
            return Response(
                content=b"small",
                media_type="text/plain",
            )

        @app.get("/api/large")
        @cache(ttl=60)
        async def large_endpoint():
            return Response(
                content=b"x" * 1000,
                media_type="text/plain",
            )

        client.get("/api/small")
        client.get("/api/large")

        response = client.get("/cached-records")
        assert response.status_code == 200
        data = response.json()

        records = {r["path"]: r for r in data["cached_records"]}
        assert records["/api/small"]["content_size"] == 5
        assert records["/api/large"]["content_size"] == 1000

    def test_cached_records_with_prefix(self, app, client, setup_cache):
        """Test /cached-records route with custom prefix."""
        add_routes(app, prefix="/api/cache", dependencies=[])

        @app.get("/test")
        @cache(ttl=60)
        async def test_endpoint():
            return {"data": "test"}

        client.get("/test")

        response = client.get("/api/cache/cached-records")
        assert response.status_code == 200
        data = response.json()
        assert data["total_records"] == 1

    def test_cached_records_content_preview(self, app, client, setup_cache):
        """Test that content preview is limited to 100 bytes."""
        add_routes(app, dependencies=[], include_content_preview=True)

        @app.get("/api/large")
        @cache(ttl=60)
        async def large_endpoint():
            return Response(
                content=b"x" * 500,
                media_type="text/plain",
            )

        client.get("/api/large")

        response = client.get("/cached-records")
        assert response.status_code == 200
        data = response.json()

        record = data["cached_records"][0]
        assert len(record["content_preview"]) == 100

    @pytest.mark.parametrize(
        "options", [{}, {"include_content_preview": False}], ids=["default", "off"]
    )
    def test_cached_records_can_omit_content_preview(
        self, app, client, setup_cache, options
    ):
        """Previews are off by default (#298); keys, sizes and expiry remain."""
        add_routes(app, dependencies=[], **options)

        @app.get("/api/secret")
        @cache(ttl=60)
        async def get_secret():
            return Response(
                content=b'{"token": "s3cr3t"}', media_type="application/json"
            )

        client.get("/api/secret")

        response = client.get("/cached-records")
        assert response.status_code == 200
        (record,) = response.json()["cached_records"]
        assert record["content_preview"] is None
        assert "s3cr3t" not in response.text
        # Everything but the body is still reported.
        assert record["path"] == "/api/secret"
        assert record["content_size"] == len(b'{"token": "s3cr3t"}')
        assert record["ttl_remaining"] is not None

    def test_cached_records_summary_calculations(self, app, client, setup_cache):
        """Test that summary calculations are correct."""
        add_routes(app, dependencies=[])

        @app.get("/api/test1")
        @cache(ttl=60)
        async def test1():
            return Response(content=b"a" * 500)

        @app.get("/api/test2")
        @cache(ttl=60)
        async def test2():
            return Response(content=b"b" * 300)

        client.get("/api/test1")
        client.get("/api/test2")

        response = client.get("/cached-records")
        assert response.status_code == 200
        data = response.json()

        summary = data["summary"]
        assert summary["total_entries"] == 2
        assert summary["valid_entries"] == 2
        # Should be approximately 0.78 KB (800 / 1024)
        assert 0.75 < summary["estimated_cache_size_kb"] < 0.85


class TestRoutesIntegration:
    """Integration tests for monitoring routes."""

    def test_routes_without_prefix(self, app, client, setup_cache):
        """Test that routes work without prefix."""
        add_routes(app, dependencies=[])

        @app.get("/test")
        @cache(ttl=60)
        async def test_endpoint():
            return {"data": "test"}

        client.get("/test")

        hits_response = client.get("/cached-hits")
        records_response = client.get("/cached-records")

        assert hits_response.status_code == 200
        assert records_response.status_code == 200

    def test_routes_consistency(self, app, client, setup_cache):
        """Test that both routes show consistent data."""
        add_routes(app, dependencies=[])

        @app.get("/api/consistent")
        @cache(ttl=60)
        async def consistent_endpoint():
            return Response(content=b"test data")

        client.get("/api/consistent")

        hits_response = client.get("/cached-hits")
        records_response = client.get("/cached-records")

        hits_data = hits_response.json()
        records_data = records_response.json()

        # Both should show 1 cache entry
        assert hits_data["total_entries"] == 1
        assert records_data["total_records"] == 1

        # Same path should be in both
        hit_path = hits_data["entries"][0]["path"]
        record_path = records_data["cached_records"][0]["path"]
        assert hit_path == record_path == "/api/consistent"

    def test_routes_not_cached_by_default(self, app, client, setup_cache):
        """Test that the monitoring routes themselves are not cached."""
        add_routes(app, dependencies=[])

        @app.get("/api/test")
        @cache(ttl=60)
        async def test_endpoint():
            return {"data": "test"}

        client.get("/api/test")
        client.get("/cached-hits")
        client.get("/cached-records")

        # Only the /api/test should be cached
        hits_response = client.get("/cached-hits")
        hits_data = hits_response.json()
        assert hits_data["total_entries"] == 1
        assert hits_data["entries"][0]["path"] == "/api/test"

    def test_include_in_schema_parameter(self, app):
        """Test that include_in_schema parameter works."""
        add_routes(app, include_in_schema=True, dependencies=[])

        # Check if routes are included in OpenAPI schema
        openapi_schema = app.openapi()
        assert openapi_schema is not None
        paths = openapi_schema.get("paths", {})

        # Routes should be present in the schema
        assert "/cached-hits" in paths
        assert "/cached-records" in paths

    def test_add_routes_with_dependencies_denies_unauthorized(self, setup_cache):
        """Routes registered with dependencies= must enforce those dependencies."""
        from fastapi import Depends
        from fastapi import Header
        from fastapi import HTTPException

        unauthorized_calls: list[str] = []

        def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
            if x_api_key != "secret":
                unauthorized_calls.append("denied")
                raise HTTPException(status_code=401, detail="Unauthorized")

        dep_app = FastAPI()
        dep_client = TestClient(dep_app, raise_server_exceptions=False)
        add_routes(dep_app, dependencies=[Depends(require_api_key)])

        # Request without the header → 401
        r = dep_client.get("/cached-hits")
        assert r.status_code == 401
        assert unauthorized_calls

        # Request with correct header → 200
        r2 = dep_client.get("/cached-hits", headers={"x-api-key": "secret"})
        assert r2.status_code == 200


class TestDependenciesRequired:
    """add_routes() requires dependencies (#298)."""

    def test_leaving_dependencies_out_raises(self, app):
        """Omitting dependencies fails when the app is set up."""
        with pytest.raises(TypeError, match="dependencies"):
            add_routes(app)  # type: ignore[call-arg]

    def test_none_raises(self, app):
        """An untyped caller cannot pass None to skip the choice."""
        with pytest.raises(TypeError, match=r"dependencies=\[\]") as info:
            add_routes(app, dependencies=None)  # type: ignore[arg-type]

        assert "issues/298" in str(info.value)
        assert "/cached-hits" not in {r.path for r in app.routes}

    def test_dependencies_is_keyword_only(self, app):
        """A 0.3.x positional call fails instead of mounting unguarded."""
        with pytest.raises(TypeError, match="positional"):
            add_routes(app, "", False, [])  # type: ignore[call-arg]  # noqa: FBT003

    def test_empty_dependencies_mounts_unguarded(self, app, client, setup_cache):
        """An explicit dependencies=[] is a deliberate opt-out."""
        add_routes(app, dependencies=[])

        assert client.get("/cached-hits").status_code == 200

    def test_prefix_and_include_in_schema_stay_positional(self, app, client):
        """Only the arguments after include_in_schema became keyword-only."""
        add_routes(app, "/admin", True, dependencies=[])  # noqa: FBT003

        assert client.get("/admin/cached-hits").status_code == 200
        assert "/admin/cached-hits" in client.get("/openapi.json").json()["paths"]


def _report_expired(backend: MemoryBackend, key: str, entry: CacheEntry) -> None:
    """Make ``get_cache_data`` return an entry whose expiry has passed.

    The built-in backends never list an expired entry (#178), but one can
    expire between the listing and the route reading the clock, and a
    third-party backend may list them.
    """

    async def get_cache_data() -> dict[str, tuple[CacheEntry, float | None]]:
        return {key: (entry, time.time() - 1.0)}

    backend.get_cache_data = get_cache_data  # type: ignore[method-assign]


class TestExpiredEntryMonitoring:
    """Test monitoring routes show expired entries correctly."""

    def test_cached_hits_shows_expired_entry(self, app, client, setup_cache):
        """/cached-hits marks is_expired=True for entries whose TTL has passed."""
        add_routes(app, dependencies=[])

        # TestClient sends Host: testserver by default
        cache_key = "http:v3|http|GET|testserver|/expired-route|"
        expired_entry = CacheEntry(
            fingerprint='W/"expiredtag"', content=b"old data", media_type="text/plain"
        )
        _report_expired(setup_cache, cache_key, expired_entry)

        response = client.get("/cached-hits")
        assert response.status_code == 200
        data = response.json()

        expired_records = [r for r in data["entries"] if r["path"] == "/expired-route"]
        assert len(expired_records) == 1
        assert expired_records[0]["is_expired"] is True
        assert expired_records[0]["ttl_remaining"] <= 0

    def test_cached_records_shows_expired_entry(self, app, client, setup_cache):
        """/cached-records marks is_expired=True for entries whose TTL has passed."""
        add_routes(app, dependencies=[])

        cache_key = "http:v3|http|GET|testserver|/expired-data|"
        expired_entry = CacheEntry(
            fingerprint='W/"expireddata"', content=b"stale", media_type="text/plain"
        )
        _report_expired(setup_cache, cache_key, expired_entry)

        response = client.get("/cached-records")
        assert response.status_code == 200
        data = response.json()

        expired_records = [
            r for r in data["cached_records"] if r["path"] == "/expired-data"
        ]
        assert len(expired_records) == 1
        assert expired_records[0]["is_expired"] is True
        assert expired_records[0]["ttl_remaining"] <= 0


class TestMonitoringEdgeCases:
    """Entries that are not route responses, and a proxy with no backend at all."""

    def test_non_route_keys_are_skipped(self, app, client, setup_cache):
        """A CacheManager/state key has no http:v3|http|method|host|path shape and must not be listed."""
        add_routes(app, dependencies=[])
        setup_cache.cache["cache:plain-value"] = CacheItem(
            value=CacheEntry(fingerprint="x", content=b"1"), expiry=None
        )
        setup_cache.cache["http:v3|http|GET|testserver|/route|"] = CacheItem(
            value=CacheEntry(fingerprint="y", content=b"2"), expiry=None
        )

        hits = client.get("/cached-hits").json()
        records = client.get("/cached-records").json()

        assert [h["path"] for h in hits["entries"]] == ["/route"]
        assert [r["path"] for r in records["cached_records"]] == ["/route"]

    def test_routes_answer_empty_when_no_backend_is_configured(self, app, client):
        add_routes(app, dependencies=[])
        BackendProxy.set(None)

        hits = client.get("/cached-hits").json()
        records = client.get("/cached-records").json()

        assert hits["total_entries"] == 0
        assert hits["summary"]["cached_paths"] == []
        assert records["total_records"] == 0
        assert records["summary"]["estimated_cache_size_kb"] == 0.0


class TestEntryNamedFields:
    """``/cached-hits`` counts entries under entry names (#336).

    The ``cached_hits`` and ``*_hits`` fields that held the same values were
    deprecated in 0.5.1 and removed in 0.6.0 (#507).
    """

    def test_the_hits_fields_are_gone(
        self, app: FastAPI, client: TestClient, setup_cache: MemoryBackend
    ) -> None:
        add_routes(app, dependencies=[])

        @app.get("/a")
        @cache(ttl=60)
        async def a() -> dict[str, str]:
            return {"a": "1"}

        @app.get("/b")
        @cache(ttl=60)
        async def b() -> dict[str, str]:
            return {"b": "1"}

        client.get("/a")
        client.get("/b")
        data = client.get("/cached-hits").json()

        assert data["total_entries"] == 2
        assert data["valid_entries"] == 2
        assert data["expired_entries"] == 0
        assert {e["path"] for e in data["entries"]} == {"/a", "/b"}
        # The deprecated names are gone.
        for name in ("cached_hits", "total_hits", "valid_hits", "expired_hits"):
            assert name not in data, name

    def test_an_expired_entry_is_counted_as_expired(
        self, app: FastAPI, client: TestClient, setup_cache: MemoryBackend
    ) -> None:
        add_routes(app, dependencies=[])
        _report_expired(
            setup_cache,
            "http:v3|http|GET|testserver|/old|",
            CacheEntry(fingerprint='W/"old"', content=b"old"),
        )

        data = client.get("/cached-hits").json()

        assert data["total_entries"] == 1
        assert data["valid_entries"] == 0
        assert data["expired_entries"] == 1
        # An expired entry is not a cached route.
        assert data["unique_routes"] == 0
        assert data["summary"]["cached_paths"] == []

    def test_openapi_has_only_the_entry_fields(
        self, app: FastAPI, client: TestClient
    ) -> None:
        add_routes(app, include_in_schema=True, dependencies=[])

        schema = client.get("/openapi.json").json()["components"]["schemas"]
        properties = schema["CacheHitsResponse"]["properties"]

        assert set(properties) == {
            "entries",
            "total_entries",
            "valid_entries",
            "expired_entries",
            "unique_routes",
            "summary",
        }
        assert not any("deprecated" in value for value in properties.values())
