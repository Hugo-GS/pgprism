"""Local Web Configuration UI for PostgreSQL MCP Server."""

import hashlib
import hmac
import html
import json
import os
import secrets
import sqlite3
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from src.credentials import CredentialStoreError
from src.database import DatabaseManager, close_all_pools, sanitize_error_message
from src.storage import (
    CredentialReentryRequiredError,
    Profile,
    ProfileCreate,
    ProfileStorage,
    ProfileUpdate,
    PublicProfile,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_FILE = STATIC_DIR / "index.html"

SESSION_COOKIE_NAME = "pgprism_session"
TOKEN_HEADER_NAME = "x-pgprism-token"  # noqa: S105

_ALLOWED_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_UI_PREVIEW_PATHS = frozenset({"/ui/explain-viewer", "/ui/data-grid"})

_MAIN_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "object-src 'none'; "
    "base-uri 'none'"
)
_UI_PREVIEW_CSP = (
    "default-src 'none'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "img-src data:; "
    "connect-src 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'; "
    "object-src 'none'; "
    "base-uri 'none'"
)


def _derive_session_value(auth_token: str) -> str:
    return hmac.new(auth_token.encode("utf-8"), b"pgprism-web-session", hashlib.sha256).hexdigest()


def _is_allowed_host(host_header: str | None) -> bool:
    """Allow only loopback hosts to prevent DNS rebinding against localhost."""
    if not host_header:
        return False
    raw = host_header.strip().lower()
    if not raw or any(ch in raw for ch in ("/", "\\", "@", " ", "\t", ",")):
        return False
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return False
        hostname = raw[1:end]
        rest = raw[end + 1 :]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return False
            port = int(rest[1:])
            if not (1 <= port <= 65535):
                return False
    elif ":" in raw:
        hostname, port_str = raw.rsplit(":", 1)
        if not port_str.isdigit():
            return False
        port = int(port_str)
        if not (1 <= port <= 65535):
            return False
    else:
        hostname = raw
    return hostname in _ALLOWED_HOSTNAMES


def _origin_matches_host(
    url_value: str, expected_scheme: str, expected_host: str, *, allow_path: bool
) -> bool:
    raw = url_value.strip()
    if not raw or raw.lower() == "null":
        return False
    parsed = urlparse(raw)
    if parsed.scheme.lower() != expected_scheme.lower():
        return False
    if parsed.netloc.lower() != expected_host.strip().lower():
        return False
    return allow_path or (parsed.path in ("", "/") and not parsed.query and not parsed.fragment)


def _extract_header_token(request: Request) -> str | None:
    direct = request.headers.get(TOKEN_HEADER_NAME)
    if direct:
        return direct.strip()
    auth = request.headers.get("authorization")
    if auth and auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def _has_forbidden_origin_headers(request: Request) -> bool:
    """Return True if any present browser origin/fetch header indicates a cross-origin request."""
    host = (request.headers.get("host") or "").strip()
    scheme = request.url.scheme

    sec_fetch_site = request.headers.get("sec-fetch-site")
    if sec_fetch_site is not None and sec_fetch_site.strip().lower() != "same-origin":
        return True

    origin = request.headers.get("origin")
    if origin is not None and not _origin_matches_host(origin, scheme, host, allow_path=False):
        return True

    referer = request.headers.get("referer")
    return (
        origin is None
        and referer is not None
        and not _origin_matches_host(referer, scheme, host, allow_path=True)
    )


def _has_same_origin_signal(request: Request) -> bool:
    """Return True when at least one same-origin browser header is present (already validated)."""
    return any(
        request.headers.get(name) is not None for name in ("origin", "referer", "sec-fetch-site")
    )


def _set_session_cookie(response: Response, request: Request, session_value: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_value,
        httponly=True,
        samesite="strict",
        secure=(request.url.scheme == "https"),
        path="/",
    )


def _apply_security_headers(request: Request, response: Response) -> Response:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        _UI_PREVIEW_CSP if request.url.path in _UI_PREVIEW_PATHS else _MAIN_CSP
    )
    if request.url.path.startswith(("/api/", "/auth/")) or "token" in request.query_params:
        response.headers["Cache-Control"] = "no-store"
    return response


def _render_unlock_page(error_message: str | None = None) -> HTMLResponse:
    error_html = (
        f'<p class="err" role="alert">{html.escape(error_message)}</p>' if error_message else ""
    )
    body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>PgPrism — Unlock Local Session</title>
  <style>
    :root {{ color-scheme: dark; }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 24px;
      background: #101112; color: #f1f2f4;
      font-size: 14px; line-height: 1.5;
      font-family: Inter, ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }}
    main {{
      width: min(420px, 100%); border: 1px solid #494c51; border-radius: 8px;
      padding: 24px; background: #101112;
    }}
    h1 {{ margin: 0 0 8px; font-size: 18px; font-weight: 650; }}
    p {{ margin: 0 0 16px; color: #b0b4bb; font-size: 13px; }}
    label {{ display: block; font-size: 12px; color: #b0b4bb; margin-bottom: 6px; }}
    input {{
      width: 100%; height: 36px; padding: 0 10px; border-radius: 5px;
      border: 1px solid #343940; background: #23262a; color: #f1f2f4;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px;
    }}
    button {{
      margin-top: 12px; width: 100%; height: 36px; border: 1px solid #00768d;
      border-radius: 5px; background: #00768d; color: #fff; font-weight: 600; cursor: pointer;
    }}
    button:hover {{ background: #00667c; }}
    .err {{
      padding: 8px 10px; border-radius: 5px; border: 1px solid #f3a0ab;
      background: #301b21; color: #f3a0ab; font-size: 12px;
    }}
  </style>
</head>
<body>
  <main>
    <h1>PgPrism Local Session</h1>
    <p>Open the URL with <code>?token=...</code> printed in your terminal, or paste the startup
    token below to unlock this browser session.</p>
    {error_html}
    <form method="POST" action="/auth/login">
      <label for="token">Startup Token</label>
      <input id="token" name="token" type="password" autocomplete="off" required autofocus>
      <button type="submit">Unlock Session</button>
    </form>
  </main>
</body>
</html>"""
    return HTMLResponse(content=body, status_code=status.HTTP_401_UNAUTHORIZED)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize profile storage at startup and release pools at shutdown."""
    try:
        if app.state.storage is None:
            app.state.storage = ProfileStorage()
        yield
    finally:
        close_all_pools()


def create_app(
    storage: ProfileStorage | None = None,
    *,
    auth_token: str | None = None,
) -> FastAPI:
    """Creates the FastAPI configuration app."""
    app = FastAPI(title="PgPrism Configuration", lifespan=lifespan)
    app.state.storage = storage
    token = auth_token if auth_token is not None else secrets.token_urlsafe(32)
    app.state.auth_token = token
    app.state.session_cookie_value = _derive_session_value(token)

    def get_storage() -> ProfileStorage:
        return app.state.storage

    @app.middleware("http")
    async def local_security_middleware(request: Request, call_next):
        if not _is_allowed_host(request.headers.get("host")):
            return _apply_security_headers(
                request,
                JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={"detail": "Forbidden host header."},
                ),
            )

        path = request.url.path
        method = request.method.upper()
        expected_token: str = app.state.auth_token
        expected_session: str = app.state.session_cookie_value

        if method in _MUTATING_METHODS and _has_forbidden_origin_headers(request):
            return _apply_security_headers(
                request,
                JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={"detail": "Cross-origin mutating request blocked."},
                ),
            )

        if method == "GET" and path == "/" and "token" in request.query_params:
            query_token = request.query_params.get("token", "")
            if query_token and secrets.compare_digest(query_token, expected_token):
                redirect = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
                _set_session_cookie(redirect, request, expected_session)
                return _apply_security_headers(request, redirect)
            return _apply_security_headers(request, _render_unlock_page("Invalid access token."))

        if method == "POST" and path == "/auth/login":
            response = await call_next(request)
            return _apply_security_headers(request, response)

        header_token = _extract_header_token(request)
        has_header_auth = header_token is not None and secrets.compare_digest(
            header_token, expected_token
        )
        cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
        has_cookie_auth = cookie_val is not None and secrets.compare_digest(
            cookie_val, expected_session
        )

        if not (has_header_auth or has_cookie_auth):
            if method == "GET" and path == "/":
                return _apply_security_headers(request, _render_unlock_page())
            return _apply_security_headers(
                request,
                JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={
                        "detail": (
                            "Authentication required. Open the URL with ?token=... "
                            "printed by PgPrism."
                        )
                    },
                ),
            )

        if (
            method in _MUTATING_METHODS
            and not has_header_auth
            and not _has_same_origin_signal(request)
        ):
            return _apply_security_headers(
                request,
                JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={"detail": "Missing same-origin header on mutating request."},
                ),
            )

        response = await call_next(request)
        return _apply_security_headers(request, response)

    @app.exception_handler(CredentialStoreError)
    async def credential_store_error(_request, error: CredentialStoreError):
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": str(error)}
        )

    @app.exception_handler(CredentialReentryRequiredError)
    async def credential_reentry_required(_request, error: CredentialReentryRequiredError):
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST, content={"detail": str(error)}
        )

    @app.exception_handler(sqlite3.IntegrityError)
    async def sqlite_integrity_error(_request, _error: sqlite3.IntegrityError):
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": "Profile conflicts with an existing record."},
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_error(_request, error: RequestValidationError):
        # Even a missing unrelated field can include the entire body in "input".
        # Return only validation metadata, never raw inputs or exception context.
        details = [{key: item[key] for key in ("type", "loc", "msg")} for item in error.errors()]
        return JSONResponse(status_code=422, content={"detail": details})

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.post("/auth/login")
    async def auth_login(request: Request):
        body = await request.body()
        if len(body) > 4096:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Authentication request body too large.",
            )
        content_type = (request.headers.get("content-type") or "").lower()
        is_json = content_type.startswith("application/json")
        provided_token = ""
        if is_json:
            try:
                parsed_json = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={"detail": "Invalid JSON payload."},
                )
            if isinstance(parsed_json, dict) and isinstance(parsed_json.get("token"), str):
                provided_token = parsed_json["token"].strip()
        else:
            parsed_form = parse_qs(body.decode("utf-8", errors="ignore"))
            values = parsed_form.get("token")
            if values:
                provided_token = values[0].strip()

        expected_token: str = app.state.auth_token
        if not provided_token or not secrets.compare_digest(provided_token, expected_token):
            if is_json:
                return JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={"detail": "Invalid access token."},
                )
            return _render_unlock_page("Invalid access token.")

        response: Response = (
            JSONResponse({"authenticated": True})
            if is_json
            else RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
        )
        _set_session_cookie(response, request, app.state.session_cookie_value)
        return response

    @app.post("/auth/logout")
    def auth_logout():
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return response

    @app.get("/", response_class=FileResponse)
    def index():
        if not INDEX_FILE.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Configuration UI template not found.",
            )
        return FileResponse(INDEX_FILE)

    @app.get("/ui/explain-viewer", response_class=FileResponse)
    def ui_explain_viewer():
        file_path = STATIC_DIR / "ui" / "explain_viewer.html"
        if not file_path.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Explain viewer UI component not found.",
            )
        return FileResponse(file_path)

    @app.get("/ui/data-grid", response_class=FileResponse)
    def ui_data_grid():
        file_path = STATIC_DIR / "ui" / "data_grid.html"
        if not file_path.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Data grid UI component not found.",
            )
        return FileResponse(file_path)

    @app.get("/api/info")
    def get_info():
        repo_root = Path(__file__).resolve().parent.parent
        venv_python = repo_root / ".venv" / "bin" / "python3"
        python_exec = str(venv_python) if venv_python.exists() else sys.executable
        cli_command = repo_root / ".venv" / "bin" / "pgprism"
        if not cli_command.exists():
            cli_command = repo_root / ".venv" / "bin" / "mcp-postgresql"
        active = get_storage().get_active_profile()
        return {
            "project_root": str(repo_root),
            "python_executable": python_exec,
            "cli_command": str(cli_command) if cli_command.exists() else "pgprism",
            "server_module": "src.server",
            "active_profile": active.name if active else None,
            "active_database": active.database if active else None,
        }

    @app.get("/api/profiles", response_model=list[PublicProfile])
    def list_profiles(q: str | None = None):
        if q and q.strip():
            return get_storage().search_profiles(q.strip())
        return get_storage().list_profiles()

    @app.post("/api/profiles", response_model=PublicProfile, status_code=status.HTTP_201_CREATED)
    def create_profile(payload: ProfileCreate):
        store = get_storage()
        existing = store.get_profile_by_name(payload.name)
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Profile with name '{payload.name}' already exists.",
            )
        return store.save_profile(payload)

    @app.get("/api/profiles/{profile_id}", response_model=PublicProfile)
    def get_profile(profile_id: int):
        profile = get_storage().get_profile(profile_id)
        if not profile:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Profile with id {profile_id} not found.",
            )
        return profile

    @app.patch("/api/profiles/{profile_id}", response_model=PublicProfile)
    def update_profile(profile_id: int, payload: ProfileUpdate):
        store = get_storage()
        if payload.name is not None:
            existing = store.get_profile_by_name(payload.name)
            if existing and existing.id != profile_id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Profile with name '{payload.name}' already exists.",
                )
        updated = store.partial_update_profile(profile_id, payload)
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Profile with id {profile_id} not found.",
            )
        return updated

    @app.post("/api/profiles/{profile_id}/activate", response_model=PublicProfile)
    def activate_profile(profile_id: int):
        profile = get_storage().set_active_profile(profile_id)
        if not profile:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Profile with id {profile_id} not found.",
            )
        return profile

    @app.delete("/api/profiles/{profile_id}")
    def delete_profile(profile_id: int):
        success = get_storage().delete_profile(profile_id)
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Profile with id {profile_id} not found.",
            )
        return {"success": True}

    @app.get("/api/profiles/{profile_id}/databases", response_model=list[str])
    def list_profile_databases(profile_id: int):
        profile = get_storage().get_profile(profile_id)
        if not profile:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Profile with id {profile_id} not found.",
            )
        db = DatabaseManager(profile)
        try:
            return db.list_databases()
        except Exception as e:
            safe_error = sanitize_error_message(str(e), profile.password)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to query server databases: {safe_error}",
            ) from e

    @app.post("/api/profiles/test")
    def test_profile_connection(payload: ProfileCreate):
        temp_profile = Profile(
            id=0,
            name=payload.name,
            host=payload.host,
            port=payload.port,
            database=payload.database,
            username=payload.username,
            password=payload.password,
            sslmode=payload.sslmode,
            statement_timeout_ms=payload.statement_timeout_ms,
            is_active=False,
            created_at="",
            updated_at="",
        )
        db = DatabaseManager(temp_profile)
        success, msg = db.test_connection()
        return {"success": success, "message": msg}

    return app


app = create_app()


def _resolve_port() -> int:
    raw = os.environ.get("PGPRISM_WEB_PORT", "8000")
    try:
        port = int(raw)
    except ValueError:
        return 8000
    return port if 1 <= port <= 65535 else 8000


def main():
    """Runs the local web configuration server on 127.0.0.1."""
    port = _resolve_port()
    token: str = app.state.auth_token
    print(f"\nPgPrism Web UI: http://127.0.0.1:{port}/?token={token}\n", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, reload=False)


if __name__ == "__main__":
    main()
