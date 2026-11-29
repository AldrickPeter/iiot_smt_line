"""A throwaway place in PostgreSQL for the L4 tests.

Where the tests run, in order of preference:
1. $L4_TEST_DSN, if set (CI: a Postgres or TimescaleDB service container);
2. a private local server from the `pgserver` package (no install needed);
3. the hosted database in $DATABASE_URL (or cloud/.env), if pgserver is
   unavailable or $L4_TEST_USE_DATABASE_URL=1.

Each test gets its own empty schema (l4test_<random>) with the L4 schema
applied, and the schema is dropped afterwards, so nothing in `public` is
touched, even on the hosted database.

Without psycopg installed (pip install -r cloud/requirements.txt) the L4
tests are skipped, so the root test suite still runs.
"""

import os
import tempfile
import uuid

import pytest

try:
    import psycopg  # noqa: F401
except ImportError:
    collect_ignore_glob = ["test_*.py"]


def _hosted_dsn():
    from cloud.ingest.db import dsn_from_env
    try:
        return dsn_from_env("DATABASE_URL", "L4_DSN")
    except SystemExit:
        return None


@pytest.fixture(scope="session")
def server_dsn():
    if os.environ.get("L4_TEST_DSN"):
        yield os.environ["L4_TEST_DSN"]
        return
    if os.environ.get("L4_TEST_USE_DATABASE_URL") != "1":
        try:
            import pgserver
            server = pgserver.get_server(tempfile.mkdtemp(prefix="l4test-"), cleanup_mode="delete")
            yield server.get_uri()
            return
        except Exception as exc:   # not installed, or it cannot start on this machine
            reason = f"pgserver unavailable ({exc})"
    else:
        reason = "L4_TEST_USE_DATABASE_URL=1"
    dsn = _hosted_dsn()
    if dsn is None:
        pytest.skip(f"{reason}, and no DATABASE_URL / L4_TEST_DSN to test against")
    yield dsn


@pytest.fixture
def db(server_dsn):
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row

    from cloud.ingest.db import apply_schema
    from cloud.seed.master import seed_defaults

    schema = f"l4test_{uuid.uuid4().hex[:12]}"
    conn = psycopg.connect(server_dsn, row_factory=dict_row)
    conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
    conn.commit()
    try:
        apply_schema(conn)
        seed_defaults(conn)
        conn.commit()
        yield conn
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        conn.commit()
        conn.close()


@pytest.fixture
def as_dashboard():
    """Switch a connection to dashboard_ro, or skip if this login may not (some hosted providers)."""
    import psycopg

    def switch(conn):
        try:
            conn.execute("SET ROLE dashboard_ro")
        except psycopg.errors.InsufficientPrivilege as exc:
            conn.rollback()
            pytest.skip(f"cannot SET ROLE dashboard_ro here: {exc}")
    return switch
