import json
import warnings
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from pydantic_settings.exceptions import SettingsError

from app.config import Settings
from app.routes import InvalidPath, Service, build_services, build_target_url
from app.security import get_current_user
from main import app

API_KEY = {"X-API-Key": "unused"}


@pytest.fixture
def make_settings(monkeypatch):
    """Build Settings from environment variables only, ignoring any real .env file."""
    monkeypatch.setenv("SECRET_KEY", "x")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@h/db")
    for name in ("DOWNSTREAM_SERVICES", "DOWNSTREAM_HELLO_URL", "DOWNSTREAM_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)

    def make(**env):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return Settings(_env_file=None)

    return make


# --- Registry configuration -------------------------------------------------


def test_no_services_configured_means_an_empty_registry(make_settings):
    assert make_settings().services == {}


def test_several_services_can_be_registered(make_settings):
    settings = make_settings(
        DOWNSTREAM_SERVICES=json.dumps(
            {
                "hello": {"url": "http://downstream:8001"},
                "billing": {"url": "https://billing.internal/api/", "timeout": 5},
            }
        )
    )

    assert set(settings.services) == {"hello", "billing"}
    assert (
        settings.services["billing"].url == "https://billing.internal/api"
    )  # trailing slash removed
    assert settings.services["billing"].timeout == 5
    assert settings.services["hello"].timeout is None


def test_a_plain_url_is_accepted_as_shorthand(make_settings):
    settings = make_settings(DOWNSTREAM_SERVICES='{"orders": "http://orders:9000/"}')

    assert settings.services["orders"].url == "http://orders:9000"


def test_the_old_hello_setting_still_registers_the_hello_service(make_settings):
    settings = make_settings(DOWNSTREAM_HELLO_URL="http://downstream:8001")

    assert settings.services["hello"].url == "http://downstream:8001"


def test_an_explicit_hello_entry_wins_over_the_old_setting(make_settings):
    settings = make_settings(
        DOWNSTREAM_HELLO_URL="http://old:1",
        DOWNSTREAM_SERVICES='{"hello": {"url": "http://new:2"}}',
    )

    assert settings.services["hello"].url == "http://new:2"


@pytest.mark.parametrize(
    "name",
    ["Hello", "has space", "-leading", "a" * 33, "under_score", "../x", "a/b", ""],
)
def test_invalid_service_names_are_rejected_at_startup(make_settings, name):
    with pytest.raises(ValidationError):
        make_settings(DOWNSTREAM_SERVICES=json.dumps({name: {"url": "http://x:1"}}))


@pytest.mark.parametrize(
    "url",
    [
        "ftp://files.internal",
        "http://",
        "not a url",
        "localhost:8000",
        "http://user:password@host:1",
        "http://host:1/path?token=1",
        "http://host:1/#section",
    ],
)
def test_invalid_service_urls_are_rejected_at_startup(make_settings, url):
    with pytest.raises(ValidationError):
        make_settings(DOWNSTREAM_SERVICES=json.dumps({"svc": {"url": url}}))


@pytest.mark.parametrize("timeout", [0, -1, 121])
def test_invalid_timeouts_are_rejected_at_startup(make_settings, timeout):
    with pytest.raises(ValidationError):
        make_settings(
            DOWNSTREAM_SERVICES=json.dumps({"svc": {"url": "http://x:1", "timeout": timeout}})
        )


def test_malformed_json_fails_at_startup(make_settings):
    with pytest.raises(SettingsError):
        make_settings(DOWNSTREAM_SERVICES="{not json")


def test_services_without_their_own_timeout_use_the_default(make_settings):
    settings = make_settings(
        DOWNSTREAM_TIMEOUT="7",
        DOWNSTREAM_SERVICES=json.dumps(
            {"fast": {"url": "http://f:1", "timeout": 2}, "normal": {"url": "http://n:1"}}
        ),
    )

    services = build_services(settings)

    assert services["fast"] == Service("fast", "http://f:1", 2.0)
    assert services["normal"] == Service("normal", "http://n:1", 7.0)


# --- Building the downstream URL ---------------------------------------------

SERVICE = Service("svc", "http://downstream:8001", 10.0)


def test_the_path_is_appended_to_the_service_url():
    assert build_target_url(SERVICE, "items/42") == "http://downstream:8001/items/42"


def test_a_service_url_with_a_prefix_keeps_it():
    service = Service("svc", "http://downstream:8001/api/v2", 10.0)

    assert build_target_url(service, "items") == "http://downstream:8001/api/v2/items"


def test_an_empty_path_is_allowed():
    assert build_target_url(SERVICE, "") == "http://downstream:8001/"


def test_special_characters_are_encoded_so_they_cannot_change_the_url_structure():
    # A decoded "?" or "#" in the path must stay data, not start a query or fragment.
    url = build_target_url(SERVICE, "search?admin=true#x")

    assert "?" not in url
    assert "#" not in url
    assert url == "http://downstream:8001/search%3Fadmin%3Dtrue%23x"


def test_spaces_and_unicode_are_encoded():
    assert build_target_url(SERVICE, "a b/é") == "http://downstream:8001/a%20b/%C3%A9"


@pytest.mark.parametrize(
    "path",
    ["..", "../admin", "a/../../b", "a/./b", "a/..", "a\\b", "a\x00b", "a\nb", "a\x7fb"],
)
def test_traversal_and_control_characters_are_rejected(path):
    # With a service URL like http://host/api/v2, "../" would escape the prefix.
    with pytest.raises(InvalidPath):
        build_target_url(SERVICE, path)


@pytest.mark.parametrize("path", ["...", "a..b", ".hidden", "file.", "v1.2/x"])
def test_dots_that_are_not_whole_segments_are_fine(path):
    assert build_target_url(SERVICE, path).startswith("http://downstream:8001/")


# --- Routing through the proxy -----------------------------------------------


@pytest.fixture
def two_services(mocked_client, fake_downstream):
    services = {
        "hello": Service("hello", "http://hello.test", 10.0),
        "billing": Service("billing", "http://billing.test/api", 3.0),
    }
    with patch.dict("main.SERVICES", services, clear=True):
        yield fake_downstream


def test_each_service_name_routes_to_its_own_downstream(mocked_client, two_services):
    seen = []

    def downstream(request):
        seen.append(f"{request.url.host}{request.url.path}")
        return httpx.Response(200, json={})

    two_services(downstream)

    mocked_client.get("/api/v1/proxy/hello/ping", headers=API_KEY)
    mocked_client.get("/api/v1/proxy/billing/invoices/7", headers=API_KEY)

    assert seen == ["hello.test/ping", "billing.test/api/invoices/7"]


def test_each_service_uses_its_own_timeout(mocked_client, two_services):
    timeouts = {}

    def downstream(request):
        timeouts[request.url.host] = request.extensions["timeout"]["read"]
        return httpx.Response(200, json={})

    two_services(downstream)

    mocked_client.get("/api/v1/proxy/hello/x", headers=API_KEY)
    mocked_client.get("/api/v1/proxy/billing/x", headers=API_KEY)

    assert timeouts == {"hello.test": 10.0, "billing.test": 3.0}


def test_service_names_are_case_sensitive(mocked_client, two_services):
    response = mocked_client.get("/api/v1/proxy/Billing/x", headers=API_KEY)

    assert response.status_code == 404


def test_an_unregistered_service_returns_404(mocked_client, two_services):
    response = mocked_client.get("/api/v1/proxy/payments/x", headers=API_KEY)

    assert response.status_code == 404
    assert response.json()["detail"] == "Service not found"


def test_encoded_dot_segments_are_rejected_before_reaching_the_downstream(
    mocked_client, two_services
):
    called = []

    def downstream(request):
        called.append(request.url.path)
        return httpx.Response(200, json={})

    two_services(downstream)

    response = mocked_client.get("/api/v1/proxy/billing/%2e%2e/%2e%2e/admin", headers=API_KEY)

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid path"
    assert called == []


def test_an_encoded_question_mark_stays_in_the_path(mocked_client, two_services):
    seen = {}

    def downstream(request):
        seen["path"] = request.url.raw_path.decode()
        seen["query"] = request.url.query
        return httpx.Response(200, json={})

    two_services(downstream)

    mocked_client.get("/api/v1/proxy/hello/search%3Fadmin=1", headers=API_KEY)

    # The downstream sees one path, not a path plus an injected query string.
    assert seen["query"] == b""
    assert seen["path"].startswith("/search%3F")


def test_the_real_query_string_is_still_forwarded(mocked_client, two_services):
    seen = {}

    def downstream(request):
        seen["query"] = request.url.query
        return httpx.Response(200, json={})

    two_services(downstream)

    mocked_client.get("/api/v1/proxy/hello/items?page=2&sort=name", headers=API_KEY)

    assert seen["query"] == b"page=2&sort=name"


# --- Service discovery --------------------------------------------------------


class FakeUser:
    id = 1
    username = "someone"


@pytest.fixture
def signed_in():
    app.dependency_overrides[get_current_user] = lambda: FakeUser()
    yield TestClient(app)
    app.dependency_overrides.pop(get_current_user, None)


def test_service_list_requires_a_login():
    response = TestClient(app).get("/api/v1/services")

    assert response.status_code in (401, 403)


def test_service_list_shows_names_and_timeouts_but_never_urls(signed_in):
    services = {
        "hello": Service("hello", "http://secret-internal-host:8001", 10.0),
        "billing": Service("billing", "http://another-secret:9000", 3.0),
    }

    with patch.dict("main.SERVICES", services, clear=True):
        response = signed_in.get("/api/v1/services")

    assert response.status_code == 200
    assert response.json() == [
        {"name": "billing", "timeout_seconds": 3.0},
        {"name": "hello", "timeout_seconds": 10.0},
    ]
    assert "secret" not in response.text


def test_service_list_is_empty_when_nothing_is_registered(signed_in):
    with patch.dict("main.SERVICES", {}, clear=True):
        response = signed_in.get("/api/v1/services")

    assert response.json() == []


# --- API documentation ----------------------------------------------------------


def test_each_proxy_method_has_its_own_unique_operation_id():
    app.openapi_schema = None  # force a rebuild so any warning is raised now
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # a "Duplicate Operation ID" warning fails the test
        schema = app.openapi()

    path = schema["paths"]["/api/v1/proxy/{service}/{path}"]
    assert set(path) == {"get", "post", "put", "patch", "delete"}
    operation_ids = [operation["operationId"] for operation in path.values()]
    assert len(set(operation_ids)) == 5
