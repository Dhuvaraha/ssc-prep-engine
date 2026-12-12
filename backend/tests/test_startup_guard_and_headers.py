import asyncio

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.core.release import current_release_id
from app.core.startup_guard import assert_safe_jwt_secret, is_production_runtime
from app.main import app

POSTGRES = "postgresql+psycopg://user:pw@db.example.com:5432/postgres"
SQLITE = "sqlite:///./ssc_prep.db"
STRONG = "k3Jx9-unit-test-only-0123456789abcdefABCDEF"


# ---- production JWT secret guard ------------------------------------------

@pytest.mark.parametrize("secret", ["change-me", "Change-Me", " changeme ", "secret", "", "short-secret"])
def test_production_refuses_default_placeholder_or_short_secrets(secret):
    with pytest.raises(RuntimeError):
        assert_safe_jwt_secret(jwt_secret=secret, database_url=POSTGRES, environ={})


def test_refusal_message_never_echoes_the_rejected_secret():
    rejected = "Zq7-rejected-but-too-short"[:15]  # unique, under the minimum length
    with pytest.raises(RuntimeError) as error:
        assert_safe_jwt_secret(jwt_secret=rejected, database_url=POSTGRES, environ={})
    assert rejected not in str(error.value)


def test_production_accepts_a_strong_secret():
    assert_safe_jwt_secret(jwt_secret=STRONG, database_url=POSTGRES, environ={})


def test_local_development_and_tests_with_sqlite_are_unaffected():
    assert_safe_jwt_secret(jwt_secret="change-me", database_url=SQLITE, environ={})
    assert is_production_runtime(SQLITE, {}) is False


def test_render_runtime_counts_as_production_even_with_sqlite():
    assert is_production_runtime(SQLITE, {"RENDER": "true"}) is True
    with pytest.raises(RuntimeError):
        assert_safe_jwt_secret(jwt_secret="change-me", database_url=SQLITE, environ={"RENDER": "true"})


def test_startup_calls_the_guard_before_touching_the_database(monkeypatch):
    calls = []

    def refuse(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("guard refused")

    monkeypatch.setattr(main_module, "assert_safe_jwt_secret", refuse)

    async def start():
        async with main_module.lifespan(app):
            pass

    with pytest.raises(RuntimeError, match="guard refused"):
        asyncio.run(start())
    assert len(calls) == 1


# ---- release identification ------------------------------------------------

def test_release_prefers_operator_value_then_platform_commit_then_unknown():
    assert current_release_id({"RELEASE_SHA": "abc1234", "RENDER_GIT_COMMIT": "ffff"}) == "abc1234"
    assert current_release_id({"RENDER_GIT_COMMIT": "0123456789abcdef"}) == "0123456789abcdef"
    assert current_release_id({}) == "unknown"


@pytest.mark.parametrize("bad", ["has space", "semi;colon", "new\nline", "x" * 65, "<script>"])
def test_release_never_reflects_unsafe_text(bad):
    assert current_release_id({"RELEASE_SHA": bad}) == "unknown"


# ---- response headers ------------------------------------------------------

def test_api_responses_are_never_cacheable_and_report_the_release(monkeypatch):
    monkeypatch.setenv("RELEASE_SHA", "deadbeef1234")
    client = TestClient(app)
    for method, path in [
        ("get", "/api/v1/learn/topics/1/package"),   # 401 (auth required)
        ("get", "/api/v1/analytics/summary"),         # 401
        ("get", "/api/v1/exams"),                     # public catalog 200
        ("post", "/api/v1/auth/login"),               # 422 (no body) - still an API response
    ]:
        response = getattr(client, method)(path)
        assert response.headers["Cache-Control"] == "private, no-store", path
        assert response.headers["X-Content-Type-Options"] == "nosniff", path
        assert response.headers["X-SSC-Release"] == "deadbeef1234", path


def test_health_reports_the_release_without_forcing_api_cache_headers(monkeypatch):
    monkeypatch.delenv("RELEASE_SHA", raising=False)
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    assert response.headers["X-SSC-Release"] == "unknown"
    assert response.json() == {"status": "ok"}
