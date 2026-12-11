"""在 Doris 上执行标准 SQL 并生成结果集指纹。

评测时不做 SQL 字符串比对，而是比对执行结果。指纹需要满足：
  - 数值容差：浮点与 Decimal 统一量化到 6 位小数
  - 顺序语义：gold SQL 带 ORDER BY 时按顺序比对，否则按多重集比对
  - 稳定：同一结果集无论行序如何，指纹一致（无 ORDER BY 时）
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pymysql

from .config import DorisConfig

_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|truncate|alter|create|replace|grant|revoke|"
    r"load|outfile|dumpfile|call|set|use|rename)\b",
    re.IGNORECASE,
)
_FLOAT_QUANT = Decimal("0.000001")


class UnsafeSqlError(ValueError):
    """标准 SQL 含非只读语句时拒绝执行。"""


@dataclass(frozen=True)
class ExecResult:
    ok: bool
    columns: list[str]
    row_count: int
    ordered: bool
    fingerprint: str
    preview: list[list[Any]]
    error: str | None = None
    elapsed_ms: int = 0


def assert_read_only(sql: str) -> None:
    """标准 SQL 必须是单条 SELECT 或 WITH 查询。"""
    stripped = sql.strip().rstrip(";").strip()
    if not stripped:
        raise UnsafeSqlError("SQL 为空")
    if ";" in stripped:
        raise UnsafeSqlError("SQL 含多条语句")
    if not re.match(r"^\s*(select|with)\b", stripped, re.IGNORECASE):
        raise UnsafeSqlError("SQL 不是 SELECT 或 WITH 查询")
    hit = _FORBIDDEN.search(stripped)
    if hit:
        raise UnsafeSqlError(f"SQL 含非只读关键字: {hit.group(1)}")


def _canonical(value: Any) -> Any:
    """把单个值转成可稳定哈希的规范形式。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int,)):
        return value
    if isinstance(value, Decimal):
        return str(value.quantize(_FLOAT_QUANT).normalize())
    if isinstance(value, float):
        return str(Decimal(str(value)).quantize(_FLOAT_QUANT).normalize())
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return str(value)


def _row_key(row: tuple[Any, ...]) -> str:
    return json.dumps([_canonical(v) for v in row], ensure_ascii=False, sort_keys=True)


def fingerprint_rows(rows: list[tuple[Any, ...]], ordered: bool) -> str:
    """生成结果集指纹。有序时保留行序，无序时按多重集规范化。"""
    keys = [_row_key(r) for r in rows]
    if not ordered:
        keys.sort()
    hasher = hashlib.sha256()
    for key in keys:
        hasher.update(key.encode("utf-8"))
        hasher.update(b"\n")
    return hasher.hexdigest()[:32]


class DorisExecutor:
    """Doris 只读执行器。"""

    def __init__(self, cfg: DorisConfig) -> None:
        self._cfg = cfg

    def _connect(self) -> pymysql.connections.Connection:
        return pymysql.connect(
            host=self._cfg.host,
            port=self._cfg.port,
            user=self._cfg.user,
            password=self._cfg.password,
            database=self._cfg.database,
            charset="utf8mb4",
            connect_timeout=15,
            read_timeout=120,
        )

    def execute(self, sql: str, *, preview_limit: int = 10) -> ExecResult:
        """执行 SQL 并返回指纹。执行失败不抛异常，把错误放进 ExecResult。"""
        try:
            assert_read_only(sql)
        except UnsafeSqlError as exc:
            return ExecResult(False, [], 0, False, "", [], error=str(exc))

        import time

        started = time.monotonic()
        conn = None
        try:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(sql)
                columns = [d[0] for d in cur.description] if cur.description else []
                rows = list(cur.fetchall())
            elapsed = int((time.monotonic() - started) * 1000)
            ordered = bool(re.search(r"\border\s+by\b", sql, re.IGNORECASE))
            return ExecResult(
                ok=True,
                columns=columns,
                row_count=len(rows),
                ordered=ordered,
                fingerprint=fingerprint_rows(rows, ordered),
                preview=[[_canonical(v) for v in r] for r in rows[:preview_limit]],
                elapsed_ms=elapsed,
            )
        except Exception as exc:  # noqa: BLE001
            elapsed = int((time.monotonic() - started) * 1000)
            return ExecResult(False, [], 0, False, "", [], error=str(exc)[:400], elapsed_ms=elapsed)
        finally:
            if conn is not None:
                conn.close()
