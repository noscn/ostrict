"""Warehouse connectors and the config-file factory."""

from __future__ import annotations

from pathlib import Path

from .base import WarehouseConnector

__all__ = ["CONNECTOR_TYPES", "WarehouseConnector", "from_config"]


def from_config(cfg: dict, base_dir: str | Path = ".") -> WarehouseConnector:
    kind = (cfg or {}).get("type")
    if kind == "duckdb":
        from .duckdb import DuckDBConnector

        seed = cfg.get("seed")
        seed_sql = (Path(base_dir) / seed).read_text(encoding="utf-8") if seed else None
        return DuckDBConnector(database=_duckdb_path(cfg.get("database"), base_dir, seeded=bool(seed)),
                               seed_sql=seed_sql)
    if kind == "bigquery":
        from .bigquery import BigQueryConnector

        return BigQueryConnector(
            project=cfg["project"],
            credentials=cfg.get("credentials"),
            max_bytes=cfg.get("max_bytes"),
            location=cfg.get("location"),
        )
    if kind == "postgres":
        from .postgres import PostgresConnector

        return PostgresConnector(
            dsn=_postgres_dsn(cfg),
            statement_timeout_ms=int(cfg.get("statement_timeout_ms", 30_000)),
        )
    if kind == "snowflake":
        from .snowflake import SnowflakeConnector

        own = {"type", "statement_timeout_ms", "max_bytes"}
        return SnowflakeConnector(
            connect_args={k: v for k, v in cfg.items() if k not in own},
            statement_timeout_ms=int(cfg.get("statement_timeout_ms", 30_000)),
            max_bytes=cfg.get("max_bytes"),
        )
    if kind == "sqlite":
        from .sqlite import SQLiteConnector

        base = Path(base_dir)
        return SQLiteConnector(
            database=str(base / cfg["database"]) if cfg.get("database") else ":memory:",
            schemas={k: str(base / v) for k, v in (cfg.get("schemas") or {}).items()},
        )
    if kind in _SERVER_CONNECTORS:
        module, cls_name = _SERVER_CONNECTORS[kind]
        cls = getattr(__import__(f"{__name__}.{module}", fromlist=[cls_name]), cls_name)
        args = {k: v for k, v in cfg.items() if k not in ("type", "password_env")}
        args["password"] = _password(cfg, kind)
        if "statement_timeout_ms" in args:
            args["statement_timeout_ms"] = int(args["statement_timeout_ms"])
        return cls(**args)
    raise ValueError(f"unknown connector type '{kind}' ({' | '.join(CONNECTOR_TYPES)})")


_SERVER_CONNECTORS = {
    "mysql": ("mysql", "MySQLConnector"),
    "mariadb": ("mysql", "MySQLConnector"),
    "sqlserver": ("sqlserver", "SQLServerConnector"),
    "clickhouse": ("clickhouse", "ClickHouseConnector"),
    "trino": ("trino", "TrinoConnector"),
    "oracle": ("oracle", "OracleConnector"),
}
CONNECTOR_TYPES = ("duckdb", "postgres", "bigquery", "snowflake", "sqlite", *_SERVER_CONNECTORS)


def _password(cfg: dict, kind: str) -> str | None:
    """The password comes from the environment variable named by ``password_env``, never the file."""
    import os

    if cfg.get("password"):
        raise ValueError(
            f"{kind} connector: the config file contains a password; remove it and name an "
            "environment variable that holds it instead (password_env: MY_DB_PASSWORD)"
        )
    name = cfg.get("password_env")
    if not name:
        return None
    value = os.environ.get(name)
    if value is None:
        raise ValueError(f"{kind} connector: environment variable '{name}' is not set")
    return value



def _duckdb_path(database: str | None, base_dir: str | Path, *, seeded: bool) -> str:
    """A relative DuckDB file is read next to the config, like SQLite's; a missing one is an error.

    Opening a path that does not exist would silently create an empty database, and every
    query would then fail with "table does not exist" far from the cause. ``:memory:`` and
    DuckDB's own URL-style names (``md:...``) are passed through unchanged.
    """
    if not database or database == ":memory:" or ":" in database and not Path(database).drive:
        return database or ":memory:"
    path = Path(database)
    if not path.is_absolute():
        path = Path(base_dir) / path
    if not seeded and not path.is_file():
        raise ValueError(f"duckdb database not found: {path} (a relative path is read next to the config file)")
    return str(path)


def _postgres_dsn(cfg: dict) -> str:
    """``dsn:`` in the file (no password allowed there), or ``dsn_env:`` naming an env var."""
    import os

    from psycopg.conninfo import conninfo_to_dict

    if cfg.get("dsn_env"):
        dsn = os.environ.get(cfg["dsn_env"])
        if not dsn:
            raise ValueError(f"postgres connector: environment variable '{cfg['dsn_env']}' is not set")
        return dsn
    dsn = str(cfg.get("dsn") or "")
    if conninfo_to_dict(dsn).get("password"):
        raise ValueError(
            "postgres connector: the dsn in the config file contains a password; remove it and keep the "
            "password in the pgpass file or PGPASSWORD (or move the whole dsn to an env var via dsn_env)"
        )
    return dsn
