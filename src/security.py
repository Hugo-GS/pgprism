"""SQL AST query safety validator for PostgreSQL read-only MCP server."""

import re

import sqlglot
from sqlglot import TokenType, exp
from sqlglot.expressions.core import Expression


class SecurityError(Exception):
    """Raised when a SQL query violates read-only safety rules."""

    pass


FORBIDDEN_AST_NODES: tuple[type[Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Drop,
    exp.Alter,
    exp.Create,
    exp.TruncateTable,
    exp.Grant,
    exp.Revoke,
    exp.Commit,
    exp.Rollback,
    exp.Set,
    exp.Transaction,
    exp.Pragma,
    exp.Copy,
    exp.Into,
    exp.Lock,
    exp.Analyze,
    exp.Refresh,
    exp.Kill,
    exp.Use,
    exp.LoadData,
    exp.Attach,
    exp.Detach,
    exp.Execute,
)

ALLOWED_ROOT_NODES: tuple[type[Expression], ...] = (
    exp.Select,
    exp.SetOperation,
    exp.Subquery,
    exp.Values,
)

FORBIDDEN_FUNCTIONS: frozenset[str] = frozenset(
    {
        # Session / configuration mutation
        "set_config",
        # Backend and cluster control
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "pg_rotate_logfile",
        "pg_promote",
        "pg_log_backend_memory_contexts",
        "pg_switch_wal",
        "pg_switch_xlog",
        "pg_log_standby_snapshot",
        "pg_export_snapshot",
        "pg_import_system_collations",
        # Server filesystem access & adminpack
        "pg_read_file",
        "pg_read_binary_file",
        "pg_stat_file",
        "pg_write_file",
        "pg_file_write",
        "pg_file_rename",
        "pg_file_unlink",
        "pg_file_sync",
        # Legacy Large Object functions without underscore
        "loread",
        "lowrite",
        # External side effects / notifications
        "pg_notify",
        # Sequence mutation (defense-in-depth alongside READ ONLY transaction)
        "nextval",
        "setval",
        # Index maintenance writes
        "brin_summarize_new_values",
        "brin_summarize_range",
        "brin_desummarize_range",
        "gin_clean_pending_list",
        # Statistics snapshot reset
        "pg_stat_clear_snapshot",
    }
)

FORBIDDEN_FUNCTION_PREFIXES: tuple[str, ...] = (
    # External database connections that bypass session read-only mode (SSRF + arbitrary writes)
    "dblink",
    # Sleep / connection-exhaustion DoS
    "pg_sleep",
    # Session & transaction advisory locks
    "pg_advisory_",
    "pg_try_advisory_",
    # Large object manipulation (lo_creat, lo_create, lo_export, lo_import, lo_from_bytea, ...)
    "lo_",
    # Server directory enumeration (pg_ls_dir, pg_ls_logdir, pg_ls_waldir, ...)
    "pg_ls_",
    # Destructive statistics resets (pg_stat_reset*, pg_stat_statements_reset)
    "pg_stat_reset",
    "pg_stat_statements_reset",
    # Replication slots, origins, restore points, WAL replay, and backups
    "pg_create_",
    "pg_drop_",
    "pg_logical_slot_",
    "pg_replication_slot_",
    "pg_replication_origin_",
    "pg_wal_replay_",
    "pg_backup_",
    "pg_start_backup",
    "pg_stop_backup",
)


def _is_forbidden_function(fn_name: str) -> bool:
    return fn_name in FORBIDDEN_FUNCTIONS or fn_name.startswith(FORBIDDEN_FUNCTION_PREFIXES)


def _extract_function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return node.name.lower()
    return (node.sql_name() or node.name).lower()


def _reject_unicode_escaped_identifiers(sql: str) -> None:
    """Reject PostgreSQL Unicode-escaped identifiers (U&"...") across all sqlglot versions."""
    tokens = sqlglot.tokenize(sql, read="postgres")
    for idx, tok in enumerate(tokens):
        if (
            tok.token_type == TokenType.IDENTIFIER
            and sql[tok.start : tok.start + 3].lower() == 'u&"'
        ):
            raise SecurityError('Unicode-escaped identifiers (U&"...") are not permitted.')
        if (
            idx + 2 < len(tokens)
            and tok.text.lower() == "u"
            and tokens[idx + 1].token_type == TokenType.AMP
            and tokens[idx + 2].token_type == TokenType.IDENTIFIER
            and tokens[idx + 1].start == tok.end + 1
            and tokens[idx + 2].start == tokens[idx + 1].end + 1
        ):
            raise SecurityError('Unicode-escaped identifiers (U&"...") are not permitted.')


def _validate_explain_command(command_expr: exp.Command) -> None:
    """Validate that an EXPLAIN command wraps a strictly read-only query statement."""
    text = command_expr.expression.this if command_expr.expression else ""
    options_pattern = (
        r"^\s*(?:\([^)]*\)|\b(?:ANALYZE|VERBOSE|COSTS|BUFFERS|TIMING|SUMMARY|SETTINGS|"
        r"GENERIC_PLAN|WAL|MEMORY|FORMAT\s+(?:TEXT|XML|JSON|YAML))\b\s*)*"
    )
    match = re.match(options_pattern, text, re.IGNORECASE)
    inner_sql = text[match.end() :].strip() if match else ""
    if not inner_sql:
        raise SecurityError(f"EXPLAIN must be followed by a valid query statement, got: '{text}'")
    validate_readonly_query(inner_sql, allow_commands=False)


def validate_readonly_query(sql: str, *, allow_commands: bool = True) -> str:
    """Validate that the query contains exactly one statement and is strictly read-only.

    Returns the cleaned SQL string or raises SecurityError.
    """
    stripped = sql.strip()
    if not stripped:
        raise SecurityError("Empty query provided.")

    try:
        _reject_unicode_escaped_identifiers(stripped)
        parsed = sqlglot.parse(stripped, read="postgres")
    except SecurityError:
        raise
    except Exception as e:
        raise SecurityError(f"SQL parsing error: {e}") from e

    statements = [
        stmt for stmt in parsed if stmt is not None and not isinstance(stmt, exp.Semicolon)
    ]
    if len(statements) == 0:
        raise SecurityError("Empty query provided.")
    if len(statements) > 1:
        raise SecurityError("Multiple statements are not permitted. Execute one query at a time.")

    root = statements[0]
    cleaned = re.sub(r"(?:;\s*)+$", "", stripped)

    if isinstance(root, exp.Command):
        cmd_name = (root.this or "").upper()
        if allow_commands and cmd_name == "EXPLAIN":
            _validate_explain_command(root)
            return cleaned
        if allow_commands and cmd_name == "SHOW":
            return cleaned
        raise SecurityError(f"Command '{cmd_name}' is not permitted.")

    if not isinstance(root, ALLOWED_ROOT_NODES):
        statement_type = root.key.upper() if hasattr(root, "key") else type(root).__name__
        raise SecurityError(
            f"Statement type '{statement_type}' is not permitted. "
            "Only SELECT, EXPLAIN, and SHOW queries are allowed."
        )

    for node in root.walk():
        if isinstance(node, FORBIDDEN_AST_NODES):
            node_name = node.key.upper() if hasattr(node, "key") else type(node).__name__
            raise SecurityError(f"Forbidden mutating operation '{node_name}' detected in query.")

        if isinstance(node, exp.Command):
            raise SecurityError("Forbidden embedded command detected in query.")

        if isinstance(node, (exp.Anonymous, exp.Func)):
            fn_name = _extract_function_name(node)
            if _is_forbidden_function(fn_name):
                raise SecurityError(f"Forbidden function call '{fn_name}' is not permitted.")

    return cleaned
