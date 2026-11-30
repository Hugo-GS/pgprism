import pytest

from src.security import SecurityError, validate_readonly_query


def test_valid_select():
    sql = "SELECT id, name FROM users WHERE active = true ORDER BY id LIMIT 10"
    validated = validate_readonly_query(sql)
    assert "users" in validated.lower()


def test_valid_cte_select():
    sql = (
        "WITH active_users AS (SELECT id, name FROM users WHERE active = true) "
        "SELECT * FROM active_users"
    )
    validated = validate_readonly_query(sql)
    assert "active_users" in validated


def test_valid_explain():
    sql = "EXPLAIN SELECT * FROM users"
    validated = validate_readonly_query(sql)
    assert "EXPLAIN" in validated.upper()


def test_valid_show():
    sql = "SHOW server_version"
    validated = validate_readonly_query(sql)
    assert "SHOW" in validated.upper()


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO users (name) VALUES ('evil')",
        "UPDATE users SET name = 'evil'",
        "DELETE FROM users WHERE id = 1",
        "DROP TABLE users CASCADE",
        "ALTER TABLE users ADD COLUMN hacked boolean",
        "TRUNCATE users",
        "CREATE TABLE backdoor (id int)",
        "GRANT ALL PRIVILEGES ON DATABASE test TO evil",
    ],
)
def test_rejects_modifications(sql: str):
    with pytest.raises(SecurityError):
        validate_readonly_query(sql)


def test_rejects_data_modifying_cte():
    sql = "WITH deleted AS (DELETE FROM users RETURNING *) SELECT * FROM deleted"
    with pytest.raises(SecurityError):
        validate_readonly_query(sql)


def test_rejects_data_modifying_cte_update():
    sql = "WITH updated AS (UPDATE users SET role = 'admin' RETURNING *) SELECT * FROM updated"
    with pytest.raises(SecurityError):
        validate_readonly_query(sql)


def test_rejects_explain_with_write_query():
    sql = "EXPLAIN ANALYZE DELETE FROM users"
    with pytest.raises(SecurityError):
        validate_readonly_query(sql)


def test_rejects_multiple_statements():
    sql = "SELECT 1; DROP TABLE users;"
    with pytest.raises(SecurityError, match="Multiple statements"):
        validate_readonly_query(sql)


def test_rejects_empty_or_whitespace():
    with pytest.raises(SecurityError, match="Empty query"):
        validate_readonly_query("   ")


def test_rejects_dangerous_functions():
    sql = "SELECT pg_terminate_backend(1234)"
    with pytest.raises(SecurityError, match="Forbidden function"):
        validate_readonly_query(sql)


def test_rejects_merge():
    sql = (
        "MERGE INTO users USING source ON users.id = source.id "
        "WHEN MATCHED THEN UPDATE SET name = source.name"
    )
    with pytest.raises(SecurityError):
        validate_readonly_query(sql)


def test_rejects_transaction_controls():
    with pytest.raises(SecurityError):
        validate_readonly_query("COMMIT")
    with pytest.raises(SecurityError):
        validate_readonly_query("ROLLBACK")


def test_valid_explain_analyze_select():
    sql = "EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM users"
    validated = validate_readonly_query(sql)
    assert "EXPLAIN" in validated.upper()


def test_rejects_select_into():
    with pytest.raises(SecurityError, match="INTO"):
        validate_readonly_query("SELECT * INTO new_table FROM users")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM users FOR UPDATE",
        "SELECT * FROM users FOR NO KEY UPDATE",
        "SELECT * FROM users FOR SHARE",
        "SELECT * FROM users FOR KEY SHARE",
    ],
)
def test_rejects_row_locking(sql: str):
    with pytest.raises(SecurityError, match="LOCK"):
        validate_readonly_query(sql)


def test_rejects_copy():
    with pytest.raises(SecurityError):
        validate_readonly_query("COPY users TO '/tmp/data'")


@pytest.mark.parametrize(
    "sql",
    [
        "EXPLAIN ANALYZE INSERT INTO users (name) SELECT 'evil'",
        "EXPLAIN (ANALYZE) UPDATE users SET name = 'evil' WHERE id = 1",
        "EXPLAIN ANALYZE DELETE FROM users",
    ],
)
def test_rejects_explain_with_nested_mutation(sql: str):
    with pytest.raises(SecurityError):
        validate_readonly_query(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT set_config('session_replication_role', 'replica', false)",
        "SELECT pg_catalog.set_config('default_transaction_read_only', 'off', false)",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT pg_read_binary_file('/etc/shadow')",
        "SELECT pg_write_file('/tmp/owned', 'backdoor')",
        "SELECT pg_sleep(10)",
        "SELECT pg_advisory_lock(12345)",
        "SELECT pg_switch_wal()",
    ],
)
def test_rejects_expanded_dangerous_functions(sql: str):
    with pytest.raises(SecurityError, match="Forbidden function"):
        validate_readonly_query(sql)


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT U&"\\0073et_config"(\'statement_timeout\', \'0\', false)',
        'SELECT u&"\\0070g_sleep"(10)',
        'SELECT pg_catalog.U&"\\0070g_read_file"(\'/etc/passwd\')',
        'SELECT * FROM U&"\\0064blink"(\'dbname=mydb\', \'DELETE FROM users\') AS t(a text)',
        'SELECT U&"!0073et_config" UESCAPE \'!\' (\'statement_timeout\', \'0\', false)',
        'SELECT U&"\\+000073et_config"(\'default_transaction_read_only\', \'off\', false)',
        'EXPLAIN ANALYZE SELECT U&"\\0070g_sleep"(10)',
    ],
)
def test_rejects_unicode_escaped_identifier_bypasses(sql: str):
    with pytest.raises(SecurityError, match="Unicode-escaped"):
        validate_readonly_query(sql)


def test_rejects_unicode_escaped_identifiers_on_legacy_sqlglot_token_layout(monkeypatch):
    """Ensure U&\"...\" is still blocked if sqlglot tokenizes it as VAR('U') + AMP + IDENTIFIER."""
    from sqlglot import Token, TokenType

    from src.security import _reject_unicode_escaped_identifiers

    fake_tokens = [
        Token(TokenType.SELECT, "SELECT", start=0, end=5),
        Token(TokenType.VAR, "U", start=7, end=7),
        Token(TokenType.AMP, "&", start=8, end=8),
        Token(TokenType.IDENTIFIER, "\\0073et_config", start=9, end=24),
    ]
    monkeypatch.setattr("src.security.sqlglot.tokenize", lambda *_a, **_k: fake_tokens)
    with pytest.raises(SecurityError, match="Unicode-escaped"):
        _reject_unicode_escaped_identifiers('SELECT U&"\\0073et_config"()')


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM dblink('dbname=mydb', 'DELETE FROM users') AS t(a text)",
        "SELECT * FROM public.dblink('dbname=mydb', 'DROP TABLE users') AS t(a text)",
        "SELECT dblink_connect_u('conn', 'host=evil.example')",
        "SELECT dblink_get_result('conn')",
        "SELECT pg_stat_reset()",
        "SELECT pg_stat_reset_shared('bgwriter')",
        "SELECT pg_stat_reset_single_table_counters(12345)",
        "SELECT pg_stat_statements_reset()",
        "SELECT pg_notify('jobs', 'trigger')",
        "SELECT lo_creat(0)",
        "SELECT lo_from_bytea(0, '\\xdeadbeef')",
        "SELECT lo_put(12345, 0, '\\x01')",
        "SELECT lo_get(12345)",
        "SELECT lo_open(12345, 0)",
        "SELECT loread(1, 10)",
        "SELECT lowrite(1, '\\x01')",
        "SELECT * FROM pg_ls_logdir()",
        "SELECT * FROM pg_ls_waldir()",
        "SELECT * FROM pg_ls_tmpdir()",
        "SELECT pg_file_write('/tmp/pwn', 'x', false)",
        "SELECT pg_advisory_unlock_shared(1)",
        "SELECT pg_try_advisory_xact_lock(1)",
        "SELECT pg_create_physical_replication_slot('slot1')",
        "SELECT pg_create_logical_replication_slot('slot1', 'pgoutput')",
        "SELECT pg_drop_replication_slot('slot1')",
        "SELECT * FROM pg_logical_slot_get_changes('slot1', NULL, NULL)",
        "SELECT pg_replication_slot_advance('slot1', '0/1')",
        "SELECT pg_backup_start('lbl')",
        "SELECT pg_start_backup('lbl')",
        "SELECT nextval('users_id_seq')",
        "SELECT setval('users_id_seq', 9999)",
        "SELECT brin_summarize_new_values('my_idx')",
        "SELECT gin_clean_pending_list('my_idx')",
        "VALUES (set_config('statement_timeout', '0', false))",
        "SELECT * FROM ROWS FROM (pg_sleep(10))",
        "SELECT * FROM (SELECT 1) a, LATERAL dblink('dbname=x', 'DROP TABLE u') AS t(x text)",
    ],
)
def test_rejects_read_only_side_effect_and_bypass_functions(sql: str):
    with pytest.raises(SecurityError, match="Forbidden function"):
        validate_readonly_query(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "DO $$ BEGIN DROP TABLE users; END $$;",
        "CALL my_procedure()",
        "PREPARE p AS DELETE FROM users",
        "EXECUTE p",
        "LISTEN my_channel",
        "NOTIFY my_channel, 'payload'",
        "VACUUM users",
        "ANALYZE users",
        "REINDEX TABLE users",
        "REFRESH MATERIALIZED VIEW my_mv",
        "RESET ALL",
        "DISCARD ALL",
        "LOCK TABLE users IN ACCESS EXCLUSIVE MODE",
        "DESCRIBE users",
        "SHOW server_version; COMMIT; BEGIN READ WRITE; DROP TABLE users",
        "EXPLAIN SELECT 1; DROP TABLE users",
        "EXPLAIN EXPLAIN SELECT 1",
        "EXPLAIN SHOW server_version",
        "WITH d AS (DELETE FROM users RETURNING *) SELECT * FROM d UNION SELECT * FROM users",
        "SELECT * FROM (SELECT * FROM users FOR UPDATE) t",
        "(SELECT * FROM users FOR SHARE)",
        "SELECT 1 UNION SELECT * FROM users FOR UPDATE",
        "SELECT * INTO evil_copy FROM users UNION SELECT * FROM users",
    ],
)
def test_rejects_destructive_commands_and_nested_mutations(sql: str):
    with pytest.raises(SecurityError):
        validate_readonly_query(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 UNION SELECT 2",
        "SELECT id FROM a UNION ALL SELECT id FROM b",
        "SELECT id FROM a INTERSECT SELECT id FROM b",
        "SELECT id FROM a EXCEPT SELECT id FROM b",
        "WITH x AS (SELECT 1 AS id) SELECT id FROM x UNION SELECT 2",
        "(SELECT 1)",
        "(SELECT 1) UNION (SELECT 2)",
        "VALUES (1, 'a'), (2, 'b')",
        "SELECT 1; -- trailing comment",
        "SELECT 'U&\"not_an_identifier\"'",
        'SELECT $$U&"not_an_identifier"$$',
        'SELECT 1 /* U&"not_an_identifier" */',
        'SELECT u & "mask" FROM flags',
        "SELECT pg_size_pretty(pg_database_size(current_database()))",
        "SELECT lower(name), log(10), current_setting('server_version') FROM users",
        "EXPLAIN ANALYZE SELECT 1 UNION SELECT 2",
    ],
)
def test_allows_legitimate_readonly_queries(sql: str):
    validated = validate_readonly_query(sql)
    assert validated


def test_validate_readonly_query_can_disallow_commands():
    with pytest.raises(SecurityError, match="Command 'EXPLAIN'"):
        validate_readonly_query("EXPLAIN SELECT 1", allow_commands=False)
    with pytest.raises(SecurityError, match="Command 'SHOW'"):
        validate_readonly_query("SHOW server_version", allow_commands=False)

