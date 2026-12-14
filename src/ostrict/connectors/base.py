"""Warehouse connector protocol — the only database-specific surface."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class WarehouseConnector(Protocol):
    dialect: str

    def execute(self, sql: str, max_rows: int | None = None) -> list[dict[str, Any]]: ...

    def estimate_bytes(self, sql: str) -> int | None:
        """Bytes the query would scan, or None when the engine cannot tell."""
        ...


def require_single_select(sql: str, dialect: str, connector: str) -> None:
    """Refuse anything but exactly one SELECT, for engines without a read-only transaction."""
    import sqlglot
    from sqlglot import exp

    from ..models.errors import ERR_READ_ONLY, CompilerError

    try:
        trees = [t for t in sqlglot.parse(sql, read=dialect) if t is not None]
    except Exception as e:  # sqlglot raises several error types
        raise CompilerError(ERR_READ_ONLY, f"refused: statement does not parse ({e})") from None
    if len(trees) != 1 or not isinstance(trees[0], (exp.Select, exp.SetOperation)):
        raise CompilerError(ERR_READ_ONLY, f"refused: the {connector} connector runs exactly one SELECT statement")
