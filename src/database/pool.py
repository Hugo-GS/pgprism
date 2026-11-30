"""Connection pool management for PostgreSQL."""

import hashlib
import re
import threading
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from typing import Any, ClassVar
from urllib.parse import quote

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg_pool import ConnectionPool, PoolClosed

from src.storage import Profile

MAX_POOLS = 4
POOL_MAX_SIZE = 3
POOL_MAX_IDLE_S = 60.0
APPLICATION_NAME = "pgprism"
MAX_PG_IDENTIFIER_BYTES = 63

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_CONNINFO_PASSWORD_RE = re.compile(r"(?i)(\bpassword\s*=\s*)(?:'(?:\\.|[^'])*'|\S+)")
_URL_PASSWORD_RE = re.compile(r"(?i)(postgres(?:ql)?://[^:@/\s]+:)([^@/\s]+)(@)")


def validate_database_name(database: str) -> str:
    """Validate and normalize a PostgreSQL target database name."""
    cleaned = database.strip()
    if not cleaned:
        raise ValueError("Database name cannot be empty.")
    if _CONTROL_CHAR_RE.search(cleaned):
        raise ValueError("Database name cannot contain control characters.")
    if len(cleaned.encode("utf-8")) > MAX_PG_IDENTIFIER_BYTES:
        raise ValueError(
            f"Database name exceeds PostgreSQL's {MAX_PG_IDENTIFIER_BYTES}-byte identifier limit."
        )
    return cleaned


def sanitize_error_message(message: str, password: str | None = None) -> str:
    """Scrub connection secrets from driver or libpq error messages before surfacing them."""
    sanitized = _CONNINFO_PASSWORD_RE.sub(r"\1[REDACTED]", message)
    sanitized = _URL_PASSWORD_RE.sub(r"\1[REDACTED]\3", sanitized)
    if isinstance(password, str) and password:
        for candidate in {password, quote(password, safe="")}:
            if candidate:
                sanitized = sanitized.replace(candidate, "[REDACTED]")
    return sanitized


def _close_quietly(pools: Iterable[ConnectionPool]) -> None:
    """Closes pools, ignoring errors. Must be called outside the cache lock."""
    for pool in pools:
        with suppress(Exception):
            pool.close()


class PoolManager:
    """Manages connection pools with read-only enforcement and caching."""

    _lock = threading.Lock()
    _cache: ClassVar[OrderedDict[str, ConnectionPool]] = OrderedDict()

    def __init__(self, profile: Profile, database: str | None = None) -> None:
        self.profile = profile
        self.current_database = validate_database_name(database or profile.database or "postgres")

    def set_database(self, database: str) -> None:
        """Switches the active database for the connection."""
        self.current_database = validate_database_name(database)

    def _resolve_database(self, db_override: str | None = None) -> str:
        if db_override is not None:
            return validate_database_name(db_override)
        return self.current_database

    def get_conninfo(self, db_override: str | None = None) -> str:
        """Constructs a properly escaped PostgreSQL libpq connection string."""
        target_db = self._resolve_database(db_override)
        params: dict[str, Any] = {
            "host": self.profile.host,
            "port": self.profile.port,
            "dbname": target_db,
            "user": self.profile.username,
            "sslmode": self.profile.sslmode,
        }
        if self.profile.password:
            params["password"] = self.profile.password
        return make_conninfo(**params)

    @staticmethod
    def _pool_identity(profile: Profile, database: str) -> str:
        return f"{profile.host}:{profile.port}/{database}/{profile.username}/{profile.sslmode}"

    @staticmethod
    def _pool_key(profile: Profile, database: str) -> str:
        secret = f"{profile.password or ''}:{profile.statement_timeout_ms}"
        secret_hash = hashlib.sha256(secret.encode()).hexdigest()[:12]
        return f"{PoolManager._pool_identity(profile, database)}/{secret_hash}"

    def _connect_kwargs(self) -> dict[str, Any]:
        """Connection parameters shared by pooled and unpooled connections."""
        return {
            "options": (
                "-c default_transaction_read_only=on "
                f"-c statement_timeout={self.profile.statement_timeout_ms}"
            ),
            "connect_timeout": 5,
            "application_name": APPLICATION_NAME,
        }

    def get_pool(self, db_override: str | None = None) -> ConnectionPool:
        target_db = self._resolve_database(db_override)
        identity = self._pool_identity(self.profile, target_db)
        key = self._pool_key(self.profile, target_db)
        to_close: list[ConnectionPool] = []
        with self._lock:
            pool = self._cache.get(key)
            if pool is not None:
                self._cache.move_to_end(key)
                return pool

            for stale_key in [k for k in self._cache if k.rsplit("/", 1)[0] == identity]:
                to_close.append(self._cache.pop(stale_key))

            pool = ConnectionPool(
                self.get_conninfo(db_override=target_db),
                min_size=0,
                max_size=POOL_MAX_SIZE,
                max_idle=POOL_MAX_IDLE_S,
                open=True,
                timeout=10.0,
                kwargs=self._connect_kwargs(),
                connection_class=psycopg.Connection,
            )
            self._cache[key] = pool

            while len(self._cache) > MAX_POOLS:
                _, evicted = self._cache.popitem(last=False)
                to_close.append(evicted)

        _close_quietly(to_close)
        return pool

    @contextmanager
    def read_only_transaction(self, conn: psycopg.Connection) -> Iterator[None]:
        """Runs a transaction with explicit PostgreSQL read-only mode and statement timeout."""
        timeout_ms = int(self.profile.statement_timeout_ms)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(
                    sql.SQL("SET LOCAL statement_timeout = {}").format(sql.Literal(timeout_ms))
                )
            yield

    def _checkout(self, stack: ExitStack, db_override: str | None) -> psycopg.Connection:
        """Checks out a connection, retrying once if the pool was closed concurrently."""
        try:
            return stack.enter_context(self.get_pool(db_override).connection())
        except PoolClosed:
            return stack.enter_context(self.get_pool(db_override).connection())

    @contextmanager
    def connect(self, db_override: str | None = None) -> Iterator[psycopg.Connection]:
        """Yields a read-only connection from the pool."""
        with ExitStack() as stack:
            conn = self._checkout(stack, db_override)
            stack.enter_context(self.read_only_transaction(conn))
            yield conn

    def test_connection(self, timeout: float = 5.0) -> tuple[bool, str]:
        """Tests the connection and returns (success, message_or_version).

        Uses a single unpooled connection so failed attempts leave no pool
        retrying in the background.
        """
        kwargs = self._connect_kwargs()
        kwargs["connect_timeout"] = max(1, int(timeout))
        try:
            with (
                psycopg.connect(self.get_conninfo(), **kwargs) as conn,
                self.read_only_transaction(conn),
                conn.cursor() as cur,
            ):
                cur.execute("SELECT version();")
                row = cur.fetchone()
                version = row[0] if row else "Unknown PostgreSQL version"
                return True, version
        except Exception as e:
            return False, sanitize_error_message(str(e), self.profile.password)

    @classmethod
    def close_all(cls) -> None:
        """Closes all cached connection pools."""
        with cls._lock:
            pools = list(cls._cache.values())
            cls._cache.clear()
        _close_quietly(pools)
