"""Multi-database read-only assertion adapters (SQLite, PostgreSQL, MySQL, SQL Server).

Never fabricates successful connection or query results when a database driver
is not installed on the host.
"""

from __future__ import annotations

import importlib.util
import re
import sqlite3
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

DBEngineType = Literal["sqlite", "postgresql", "mysql", "sqlserver"]

_READ_ONLY_SQL_RE = re.compile(r"^\s*(SELECT|WITH|EXPLAIN)\b", re.IGNORECASE)
_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|ATTACH|DETACH|PRAGMA|REPLACE|VACUUM|GRANT|REVOKE|EXEC|EXECUTE)\b",
    re.IGNORECASE,
)


_SQL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")


def validate_readonly_sql(sql: str) -> str:
    """Validate that a SQL assertion query is strictly single-statement read-only."""
    stripped = _SQL_BLOCK_COMMENT_RE.sub(" ", sql or "")
    stripped = _SQL_LINE_COMMENT_RE.sub(" ", stripped).strip()
    if not stripped:
        raise ValueError("SQL assertion query cannot be empty.")
    if not _READ_ONLY_SQL_RE.match(stripped) or _FORBIDDEN_SQL_RE.search(stripped):
        raise ValueError("Only read-only SELECT/WITH/EXPLAIN SQL assertions are permitted.")
    if ";" in stripped.rstrip(";"):
        raise ValueError("Multiple SQL statements are not permitted in database assertions.")
    return stripped.rstrip(";")


class DBAssertionResult(BaseModel):
    """Structured result of a read-only database assertion."""

    engine: DBEngineType
    status: Literal["passed", "failed", "driver_not_installed", "error"]
    row_count: int = 0
    rows: list[dict[str, Any]] = Field(default_factory=list)
    latency_ms: float = 0.0
    error: str | None = None


class BaseDatabaseAdapter(ABC):
    """Contract for read-only database assertion adapters."""

    engine: DBEngineType

    @abstractmethod
    def is_driver_installed(self) -> bool: ...

    @abstractmethod
    def required_driver_hint(self) -> str: ...

    @abstractmethod
    def execute_assertion(
        self,
        connection_uri: str,
        sql: str,
        *,
        max_rows: int = 20,
        timeout_s: float = 10.0,
        expected_min_rows: int | None = None,
        expected_max_rows: int | None = None,
    ) -> DBAssertionResult: ...

    def _evaluate_row_bounds(
        self,
        rows: list[dict[str, Any]],
        latency_ms: float,
        expected_min_rows: int | None,
        expected_max_rows: int | None,
    ) -> DBAssertionResult:
        count = len(rows)
        if expected_min_rows is not None and count < expected_min_rows:
            return DBAssertionResult(
                engine=self.engine,
                status="failed",
                row_count=count,
                rows=rows,
                latency_ms=latency_ms,
                error=f"Expected at least {expected_min_rows} row(s), got {count}.",
            )
        if expected_max_rows is not None and count > expected_max_rows:
            return DBAssertionResult(
                engine=self.engine,
                status="failed",
                row_count=count,
                rows=rows,
                latency_ms=latency_ms,
                error=f"Expected at most {expected_max_rows} row(s), got {count}.",
            )
        return DBAssertionResult(
            engine=self.engine,
            status="passed",
            row_count=count,
            rows=rows,
            latency_ms=latency_ms,
        )


class SQLiteAdapter(BaseDatabaseAdapter):
    """Operational read-only SQLite adapter using Python stdlib ``sqlite3``."""

    engine: DBEngineType = "sqlite"

    def is_driver_installed(self) -> bool:
        return True

    def required_driver_hint(self) -> str:
        return "Built-in Python stdlib sqlite3"

    def execute_assertion(
        self,
        connection_uri: str,
        sql: str,
        *,
        max_rows: int = 20,
        timeout_s: float = 10.0,
        expected_min_rows: int | None = None,
        expected_max_rows: int | None = None,
    ) -> DBAssertionResult:
        t0 = time.perf_counter()
        try:
            query = validate_readonly_sql(sql)
            path = Path(connection_uri.removeprefix("sqlite:///")).resolve()
            if not path.exists():
                return DBAssertionResult(
                    engine=self.engine,
                    status="error",
                    error=f"SQLite database not found: {path}",
                )
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=timeout_s)
            conn.row_factory = sqlite3.Row
            try:
                rows = [dict(r) for r in conn.execute(query).fetchmany(max_rows)]
            finally:
                conn.close()
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return self._evaluate_row_bounds(rows, latency_ms, expected_min_rows, expected_max_rows)
        except Exception as exc:
            return DBAssertionResult(
                engine=self.engine,
                status="error",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                error=str(exc),
            )


class PostgresAdapter(BaseDatabaseAdapter):
    """PostgreSQL read-only adapter (requires ``psycopg`` or ``psycopg2``)."""

    engine: DBEngineType = "postgresql"

    def is_driver_installed(self) -> bool:
        return bool(importlib.util.find_spec("psycopg") or importlib.util.find_spec("psycopg2"))

    def required_driver_hint(self) -> str:
        return "pip install psycopg[binary]"

    def execute_assertion(
        self,
        connection_uri: str,
        sql: str,
        *,
        max_rows: int = 20,
        timeout_s: float = 10.0,
        expected_min_rows: int | None = None,
        expected_max_rows: int | None = None,
    ) -> DBAssertionResult:
        if not self.is_driver_installed():
            return DBAssertionResult(
                engine=self.engine,
                status="driver_not_installed",
                error=f"PostgreSQL driver not installed. Install with: {self.required_driver_hint()}",
            )
        t0 = time.perf_counter()
        try:
            query = validate_readonly_sql(sql)
            if importlib.util.find_spec("psycopg"):
                import psycopg  # type: ignore[import-not-found]

                conn = psycopg.connect(connection_uri, connect_timeout=int(timeout_s))
            else:
                import psycopg2  # type: ignore[import-not-found]

                conn = psycopg2.connect(connection_uri, connect_timeout=int(timeout_s))
            try:
                conn.set_session(readonly=True, autocommit=True)
                cur = conn.cursor()
                cur.execute(query)
                cols = [d[0] for d in (cur.description or [])]
                rows = [dict(zip(cols, r, strict=False)) for r in cur.fetchmany(max_rows)]
            finally:
                conn.close()
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return self._evaluate_row_bounds(rows, latency_ms, expected_min_rows, expected_max_rows)
        except Exception as exc:
            return DBAssertionResult(
                engine=self.engine,
                status="error",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                error=str(exc),
            )


class MySQLAdapter(BaseDatabaseAdapter):
    """MySQL read-only adapter (requires ``pymysql``)."""

    engine: DBEngineType = "mysql"

    def is_driver_installed(self) -> bool:
        return bool(importlib.util.find_spec("pymysql"))

    def required_driver_hint(self) -> str:
        return "pip install pymysql"

    def execute_assertion(
        self,
        connection_uri: str,
        sql: str,
        *,
        max_rows: int = 20,
        timeout_s: float = 10.0,
        expected_min_rows: int | None = None,
        expected_max_rows: int | None = None,
    ) -> DBAssertionResult:
        if not self.is_driver_installed():
            return DBAssertionResult(
                engine=self.engine,
                status="driver_not_installed",
                error=f"MySQL driver not installed. Install with: {self.required_driver_hint()}",
            )
        t0 = time.perf_counter()
        try:
            query = validate_readonly_sql(sql)
            from urllib.parse import urlparse

            import pymysql  # type: ignore[import-not-found]

            parsed = urlparse(connection_uri)
            conn = pymysql.connect(
                host=parsed.hostname or "127.0.0.1",
                port=parsed.port or 3306,
                user=parsed.username or "",
                password=parsed.password or "",
                database=(parsed.path or "").lstrip("/"),
                connect_timeout=int(timeout_s),
                read_timeout=int(timeout_s),
            )
            try:
                cur = conn.cursor(pymysql.cursors.DictCursor)
                cur.execute("SET SESSION TRANSACTION READ ONLY")
                cur.execute(query)
                rows = list(cur.fetchmany(max_rows))
            finally:
                conn.close()
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return self._evaluate_row_bounds(rows, latency_ms, expected_min_rows, expected_max_rows)
        except Exception as exc:
            return DBAssertionResult(
                engine=self.engine,
                status="error",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                error=str(exc),
            )


class SQLServerAdapter(BaseDatabaseAdapter):
    """SQL Server read-only adapter (requires ``pyodbc``)."""

    engine: DBEngineType = "sqlserver"

    def is_driver_installed(self) -> bool:
        return bool(importlib.util.find_spec("pyodbc"))

    def required_driver_hint(self) -> str:
        return "pip install pyodbc"

    def execute_assertion(
        self,
        connection_uri: str,
        sql: str,
        *,
        max_rows: int = 20,
        timeout_s: float = 10.0,
        expected_min_rows: int | None = None,
        expected_max_rows: int | None = None,
    ) -> DBAssertionResult:
        if not self.is_driver_installed():
            return DBAssertionResult(
                engine=self.engine,
                status="driver_not_installed",
                error=f"SQL Server driver not installed. Install with: {self.required_driver_hint()}",
            )
        t0 = time.perf_counter()
        try:
            query = validate_readonly_sql(sql)
            import pyodbc  # type: ignore[import-not-found]

            conn = pyodbc.connect(connection_uri, timeout=int(timeout_s), readonly=True)
            try:
                cur = conn.cursor()
                cur.execute(query)
                cols = [d[0] for d in (cur.description or [])]
                rows = [dict(zip(cols, r, strict=False)) for r in cur.fetchmany(max_rows)]
            finally:
                conn.close()
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return self._evaluate_row_bounds(rows, latency_ms, expected_min_rows, expected_max_rows)
        except Exception as exc:
            return DBAssertionResult(
                engine=self.engine,
                status="error",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                error=str(exc),
            )


_ADAPTERS: dict[DBEngineType, BaseDatabaseAdapter] = {
    "sqlite": SQLiteAdapter(),
    "postgresql": PostgresAdapter(),
    "mysql": MySQLAdapter(),
    "sqlserver": SQLServerAdapter(),
}


def get_database_adapter(engine: DBEngineType) -> BaseDatabaseAdapter:
    return _ADAPTERS[engine]


def list_database_adapter_status() -> list[dict[str, Any]]:
    return [
        {
            "engine": engine,
            "driver_installed": adapter.is_driver_installed(),
            "hint": adapter.required_driver_hint(),
        }
        for engine, adapter in _ADAPTERS.items()
    ]
