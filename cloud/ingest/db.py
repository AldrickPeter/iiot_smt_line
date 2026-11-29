"""Connection settings and schema setup for the L4 database.

    python -m cloud.ingest.db                    # create or update the schema
    python -m cloud.ingest.db --set-passwords    # also set the dashboard_ro / ingest passwords

The database is a hosted PostgreSQL (Timescale Cloud, Neon, ...) or a local
one. The connection string comes from, in order: --dsn, $DATABASE_URL,
$L4_DSN, then the same names in cloud/.env or .env at the repo root (both are
git-ignored). Any host other than this machine or the compose `db` service
must use TLS: sslmode=require is added when the URL has no sslmode, and a
weaker sslmode is refused.

Runs cloud/sql/*.sql in name order. Every file is idempotent, so this is also
the migration command after pulling a new version of the views. Run it as the
database owner (the user in the provider's connection string).
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import psycopg
from psycopg import sql

SQL_DIR = Path(__file__).resolve().parents[1] / "sql"
ROOT = SQL_DIR.parents[1]
ENV_FILES = [ROOT / "cloud" / ".env", ROOT / ".env"]
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "db", ""}
WEAK_SSLMODES = {"disable", "allow", "prefer"}


def load_env_files() -> None:
    """Read KEY=VALUE lines from cloud/.env and .env into os.environ (real env vars win)."""
    for path in ENV_FILES:
        if not path.exists():
            continue
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            os.environ.setdefault(key.strip().removeprefix("export ").strip(), value)


def require_tls(dsn: str) -> str:
    """Add sslmode=require for a remote host; refuse sslmode=disable/allow/prefer there."""
    parts = urlsplit(dsn)
    if parts.scheme not in ("postgres", "postgresql"):
        return dsn   # key=value DSNs are passed through unchanged
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if (parts.hostname or "") in LOCAL_HOSTS:
        return dsn
    mode = query.get("sslmode")
    if mode in WEAK_SSLMODES:
        raise ValueError(f"sslmode={mode} for remote host {parts.hostname}: use require or verify-full")
    if mode is None:
        query["sslmode"] = "require"
    return urlunsplit(parts._replace(query=urlencode(query)))


def dsn_from_env(*names: str) -> str:
    """The first of `names` (default DATABASE_URL, L4_DSN) that is set, with TLS enforced."""
    load_env_files()
    for name in names or ("DATABASE_URL", "L4_DSN"):
        if os.environ.get(name):
            return require_tls(os.environ[name])
    raise SystemExit("No database configured: set DATABASE_URL in cloud/.env "
                     "(see cloud/.env.example) or pass --dsn")


def apply_schema(conn: psycopg.Connection) -> list[str]:
    applied = []
    for path in sorted(SQL_DIR.glob("*.sql")):
        conn.execute(path.read_text(encoding="utf-8"))
        applied.append(path.name)
    conn.commit()
    return applied


def set_role_passwords(conn: psycopg.Connection) -> list[str]:
    """Set the login passwords of the L4 roles from $DASHBOARD_RO_PASSWORD / $INGEST_PASSWORD."""
    done = []
    for role, var in (("dashboard_ro", "DASHBOARD_RO_PASSWORD"), ("ingest", "INGEST_PASSWORD")):
        password = os.environ.get(var)
        if password:
            conn.execute(sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)))
            done.append(role)
    conn.commit()
    return done


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dsn", default=None, help="default: $DATABASE_URL from the environment or cloud/.env")
    parser.add_argument("--set-passwords", action="store_true",
                        help="set dashboard_ro / ingest passwords from DASHBOARD_RO_PASSWORD / INGEST_PASSWORD")
    args = parser.parse_args()
    load_env_files()
    dsn = require_tls(args.dsn) if args.dsn else dsn_from_env()
    with psycopg.connect(dsn) as conn:
        print("applied", ", ".join(apply_schema(conn)))
        if args.set_passwords:
            print("passwords set for", ", ".join(set_role_passwords(conn)) or "no roles (variables not set)")


if __name__ == "__main__":
    main()
