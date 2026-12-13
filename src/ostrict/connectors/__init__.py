"""Warehouse connectors and the config-file factory."""

from __future__ import annotations

from pathlib import Path

from .base import WarehouseConnector

__all__ = ["WarehouseConnector", "from_config"]


def from_config(cfg: dict, base_dir: str | Path = ".") -> WarehouseConnector:
    kind = (cfg or {}).get("type")
    if kind == "duckdb":
        from .duckdb import DuckDBConnector

        seed = cfg.get("seed")
        seed_sql = (Path(base_dir) / seed).read_text(encoding="utf-8") if seed else None
        return DuckDBConnector(database=cfg.get("database", ":memory:"), seed_sql=seed_sql)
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
    raise ValueError(f"unknown connector type '{kind}' (duckdb | bigquery | postgres | snowflake)")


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
