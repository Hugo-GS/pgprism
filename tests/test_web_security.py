"""Security tests for the local PgPrism Web UI (auth, CSRF, DNS rebinding, CSP, XSS, PATCH)."""

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from src.storage import ProfileCreate, ProfileStorage
from src.web import SESSION_COOKIE_NAME, create_app


@pytest.fixture
def web_env(tmp_path: Path):
    storage = ProfileStorage(db_path=tmp_path / "web_security.db")
    app = create_app(storage=storage)
    return app, storage


# ---------------------------------------------------------------------------
# Ephemeral startup token & session authentication
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/api/profiles",
        "/api/info",
        "/static/app.js",
        "/ui/explain-viewer",
        "/ui/data-grid",
    ],
)
def test_unauthenticated_requests_are_rejected(web_env, path: str):
    app, _ = web_env
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        res = client.get(path)
        assert res.status_code == 401
        if path == "/":
            assert "Unlock Session" in res.text
            assert app.state.auth_token not in res.text
        else:
            assert "Authentication required" in res.json()["detail"]


def test_query_token_sets_httponly_samesite_cookie_and_strips_url_token(web_env):
    app, _ = web_env
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        res = client.get(f"/?token={app.state.auth_token}", follow_redirects=False)
        assert res.status_code == 303
        assert res.headers["location"] == "/"
        assert res.headers.get("cache-control") == "no-store"

        set_cookie = res.headers.get("set-cookie", "")
        assert f"{SESSION_COOKIE_NAME}=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=strict" in set_cookie or "SameSite=Strict" in set_cookie
        # Session cookie must not expose the raw URL startup token directly.
        assert app.state.auth_token not in set_cookie

        # Subsequent authenticated browser requests succeed using the cookie.
        index_res = client.get("/")
        assert index_res.status_code == 200
        assert "PgPrism" in index_res.text

        api_res = client.get("/api/profiles")
        assert api_res.status_code == 200
        assert api_res.json() == []


def test_invalid_query_token_rejected_without_echoing_token(web_env):
    app, _ = web_env
    bad_token = "wrong-startup-token-marker"
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        res = client.get(f"/?token={bad_token}", follow_redirects=False)
        assert res.status_code == 401
        assert bad_token not in res.text
        assert SESSION_COOKIE_NAME not in res.cookies


def test_auth_login_form_json_and_logout(web_env):
    app, _ = web_env
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        # Invalid JSON login
        bad = client.post("/auth/login", json={"token": "invalid"})
        assert bad.status_code == 401
        assert "invalid" not in bad.text.lower() or "invalid access token" in bad.text.lower()

        # Valid JSON login
        ok = client.post("/auth/login", json={"token": app.state.auth_token})
        assert ok.status_code == 200
        assert ok.json() == {"authenticated": True}
        assert client.get("/api/profiles").status_code == 200

        # Logout invalidates session cookie
        out = client.post(
            "/auth/logout",
            headers={"Origin": "http://127.0.0.1:8000", "Sec-Fetch-Site": "same-origin"},
        )
        assert out.status_code == 200
        assert client.get("/api/profiles").status_code == 401

        # Valid form login redirects to /
        form_res = client.post(
            "/auth/login",
            content=f"token={app.state.auth_token}",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "http://127.0.0.1:8000",
                "Sec-Fetch-Site": "same-origin",
            },
            follow_redirects=False,
        )
        assert form_res.status_code == 303
        assert form_res.headers["location"] == "/"
        assert client.get("/api/profiles").status_code == 200


def test_bearer_header_authentication(web_env):
    app, _ = web_env
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        res = client.get(
            "/api/profiles",
            headers={"Authorization": f"Bearer {app.state.auth_token}"},
        )
        assert res.status_code == 200


# ---------------------------------------------------------------------------
# DNS Rebinding protection (Host header allowlist)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_host",
    [
        "evil.example:8000",
        "127.0.0.1.evil.example:8000",
        "localhost.evil.example:8000",
        "127.0.0.1@evil.example:8000",
        "127.0.0.1:99999",
        "localhost:notaport",
        "[::1]:99999",
    ],
)
def test_dns_rebinding_hosts_blocked(web_env, bad_host: str):
    app, _ = web_env
    with TestClient(
        app,
        base_url="http://127.0.0.1:8000",
        headers={"X-PgPrism-Token": app.state.auth_token},
    ) as client:
        res = client.get("/api/profiles", headers={"Host": bad_host})
        assert res.status_code == 403
        assert "Forbidden host" in res.json()["detail"]


@pytest.mark.parametrize("good_host", ["127.0.0.1:8000", "localhost:8000", "[::1]:8000"])
def test_loopback_hosts_allowed(web_env, good_host: str):
    app, _ = web_env
    with TestClient(
        app,
        base_url=f"http://{good_host}",
        headers={"X-PgPrism-Token": app.state.auth_token},
    ) as client:
        res = client.get("/api/profiles")
        assert res.status_code == 200


# ---------------------------------------------------------------------------
# CSRF protection (Origin / Referer / Sec-Fetch-Site)
# ---------------------------------------------------------------------------


def test_csrf_blocks_cross_origin_and_missing_origin_on_cookie_mutations(web_env):
    app, storage = web_env
    p1 = storage.save_profile(ProfileCreate(name="p1", username="reader"))
    p2 = storage.save_profile(ProfileCreate(name="p2", username="reader"))
    assert p1.is_active is True

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        # Establish browser session cookie via ?token=...
        assert client.get(f"/?token={app.state.auth_token}").status_code == 200

        # 1. Cross-origin Origin header -> 403
        res = client.post(
            f"/api/profiles/{p2.id}/activate",
            headers={"Origin": "https://evil.example"},
        )
        assert res.status_code == 403

        # 2. Sandboxed iframe Origin: null -> 403
        res = client.post(
            f"/api/profiles/{p2.id}/activate",
            headers={"Origin": "null"},
        )
        assert res.status_code == 403

        # 3. Cross-site Sec-Fetch-Site -> 403
        res = client.post(
            f"/api/profiles/{p2.id}/activate",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert res.status_code == 403

        # 4. Cross-origin Referer -> 403
        res = client.post(
            f"/api/profiles/{p2.id}/activate",
            headers={"Referer": "https://evil.example/attack.html"},
        )
        assert res.status_code == 403

        # 5. Cookie-authenticated mutation with NO Origin/Referer/Sec-Fetch-Site -> 403
        res = client.post(f"/api/profiles/{p2.id}/activate")
        assert res.status_code == 403

        # Active profile must remain untouched after all blocked attempts
        active = storage.get_active_profile()
        assert active is not None and active.id == p1.id

        # 6. Same-origin browser request with valid session cookie -> 200
        ok = client.post(
            f"/api/profiles/{p2.id}/activate",
            headers={"Origin": "http://127.0.0.1:8000", "Sec-Fetch-Site": "same-origin"},
        )
        assert ok.status_code == 200
        assert ok.json()["id"] == p2.id


def test_cross_origin_login_csrf_blocked(web_env):
    app, _ = web_env
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        res = client.post(
            "/auth/login",
            json={"token": app.state.auth_token},
            headers={"Origin": "https://evil.example"},
        )
        assert res.status_code == 403


# ---------------------------------------------------------------------------
# Security headers & CSP isolation for /ui/*
# ---------------------------------------------------------------------------


def test_security_headers_and_ui_preview_csp(web_env):
    app, _ = web_env
    with TestClient(
        app,
        base_url="http://127.0.0.1:8000",
        headers={"X-PgPrism-Token": app.state.auth_token},
    ) as client:
        index_res = client.get("/")
        assert index_res.status_code == 200
        assert index_res.headers["x-frame-options"] == "DENY"
        assert index_res.headers["x-content-type-options"] == "nosniff"
        assert index_res.headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in index_res.headers["content-security-policy"]

        api_res = client.get("/api/profiles")
        assert api_res.headers["cache-control"] == "no-store"

        for ui_path in ("/ui/explain-viewer", "/ui/data-grid"):
            ui_res = client.get(ui_path)
            assert ui_res.status_code == 200
            csp = ui_res.headers["content-security-policy"]
            assert "default-src 'none'" in csp
            assert "connect-src 'none'" in csp
            assert "frame-ancestors 'none'" in csp
            assert "form-action 'none'" in csp
            assert ui_res.headers["x-frame-options"] == "DENY"


# ---------------------------------------------------------------------------
# Credential redirection protection & PATCH null/sslmode validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "patch_payload",
    [
        {"host": "attacker.example"},
        {"port": 5433},
        {"username": "other_user"},
        {"sslmode": "disable"},
        {"sslmode": "prefer"},
    ],
)
def test_patch_destination_change_requires_password_reentry(web_env, patch_payload: dict):
    app, storage = web_env
    saved = storage.save_profile(
        ProfileCreate(
            name="prod",
            host="prod.internal",
            port=5432,
            database="app",
            username="reader",
            password="keychain-secret-value",
            sslmode="require",
        )
    )
    with TestClient(
        app,
        base_url="http://127.0.0.1:8000",
        headers={"X-PgPrism-Token": app.state.auth_token},
    ) as client:
        res = client.patch(f"/api/profiles/{saved.id}", json=patch_payload)
        assert res.status_code == 400
        assert "Re-enter the password" in res.json()["detail"]
        assert "keychain-secret-value" not in res.text

    unchanged = storage.get_profile(saved.id)
    assert unchanged == saved


def test_patch_allows_sslmode_upgrade_and_safe_fields_without_password(web_env):
    app, storage = web_env
    saved = storage.save_profile(
        ProfileCreate(
            name="prod",
            host="prod.internal",
            port=5432,
            database="app",
            username="reader",
            password="keep-my-password",
            sslmode="prefer",
        )
    )
    with TestClient(
        app,
        base_url="http://127.0.0.1:8000",
        headers={"X-PgPrism-Token": app.state.auth_token},
    ) as client:
        res = client.patch(
            f"/api/profiles/{saved.id}",
            json={
                "name": "prod-strict",
                "host": "prod.internal",
                "port": 5432,
                "username": "reader",
                "database": "analytics",
                "sslmode": "verify-full",
                "statement_timeout_ms": 60000,
            },
        )
        assert res.status_code == 200
        assert res.json()["sslmode"] == "verify-full"

    updated = storage.get_profile(saved.id)
    assert updated is not None
    assert updated.password == "keep-my-password"
    assert updated.sslmode == "verify-full"


def test_patch_null_password_preserves_saved_secret(web_env):
    app, storage = web_env
    saved = storage.save_profile(
        ProfileCreate(name="prod", username="reader", password="do-not-delete-me")
    )
    with TestClient(
        app,
        base_url="http://127.0.0.1:8000",
        headers={"X-PgPrism-Token": app.state.auth_token},
    ) as client:
        res = client.patch(f"/api/profiles/{saved.id}", json={"password": None})
        assert res.status_code == 200

    reloaded = storage.get_profile(saved.id)
    assert reloaded is not None
    assert reloaded.password == "do-not-delete-me"


@pytest.mark.parametrize(
    "field",
    ["name", "host", "port", "database", "username", "sslmode", "statement_timeout_ms"],
)
def test_patch_explicit_null_on_non_nullable_field_returns_422(web_env, field: str):
    app, storage = web_env
    saved = storage.save_profile(ProfileCreate(name="prod", username="reader", password="secret"))
    with TestClient(
        app,
        base_url="http://127.0.0.1:8000",
        headers={"X-PgPrism-Token": app.state.auth_token},
    ) as client:
        res = client.patch(f"/api/profiles/{saved.id}", json={field: None})
        assert res.status_code == 422
        assert "secret" not in res.text


def test_invalid_sslmode_rejected_and_verify_modes_accepted(web_env):
    app, _ = web_env
    with TestClient(
        app,
        base_url="http://127.0.0.1:8000",
        headers={"X-PgPrism-Token": app.state.auth_token},
    ) as client:
        bad = client.post(
            "/api/profiles",
            json={"name": "inject", "username": "reader", "sslmode": "prefer host=evil.com"},
        )
        assert bad.status_code == 422

        for mode in ("verify-ca", "verify-full"):
            ok = client.post(
                "/api/profiles",
                json={"name": f"tls-{mode}", "username": "reader", "sslmode": mode},
            )
            assert ok.status_code == 201
            assert ok.json()["sslmode"] == mode


# ---------------------------------------------------------------------------
# Static frontend XSS & postMessage regression checks
# ---------------------------------------------------------------------------


def test_frontend_xss_and_postmessage_hardening(web_env):
    app, _ = web_env
    with TestClient(
        app,
        base_url="http://127.0.0.1:8000",
        headers={"X-PgPrism-Token": app.state.auth_token},
    ) as client:
        app_js = client.get("/static/app.js").text
        assert 'escapeHtml(query.trim())' in app_js
        assert 'No profiles matching "${query.trim()}"' not in app_js

        explain_html = client.get("/ui/explain-viewer").text
        assert "event.source !== window.parent" in explain_html
        assert 'node["Actual Rows"] : (node["Plan Rows"]' not in explain_html
        assert "strong.textContent = al.title" in explain_html

        grid_html = client.get("/ui/data-grid").text
        assert "event.source !== window.parent" in grid_html
        assert "&quot;" in grid_html

        index_html = client.get("/").text
        assert 'value="verify-ca"' in index_html
        assert 'value="verify-full"' in index_html


def test_list_profile_databases_redacts_password_on_error(web_env):
    from unittest.mock import patch

    app, storage = web_env
    saved = storage.save_profile(
        ProfileCreate(name="prod", username="reader", password="top-secret-db-pass")
    )
    with (
        TestClient(
            app,
            base_url="http://127.0.0.1:8000",
            headers={"X-PgPrism-Token": app.state.auth_token},
        ) as client,
        patch("src.web.DatabaseManager") as mock_db,
    ):
        mock_db.return_value.list_databases.side_effect = RuntimeError(
            "connect failed with password=top-secret-db-pass"
        )
        res = client.get(f"/api/profiles/{saved.id}/databases")
    assert res.status_code == 500
    assert "top-secret-db-pass" not in res.text
    assert "[REDACTED]" in res.text

