"""查询模块自检：Guard 判定、Doris 分批与错误映射、CSV 落盘、执行入口三段式。

不需要 Doris / PostgreSQL / Docker：游标、连接池、身份服务、产物仓全部用假对象。
在项目根目录执行：uv run python -m app.query.check_query
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError

from app.identity.models.doris import ResolvedQueryPrincipal
from app.query.errors import (
    QueryExecutionTimeoutError,
    QueryPermissionDeniedError,
    QueryRejectedError,
    QueryResultShapeError,
)
from app.query.models.execution import (
    AnalysisQueryResult,
    QueryBatch,
    QueryExecutionOptions,
)
from app.query.repositories.doris import DorisQueryRepository
from app.query.services import execution_handler as handler_module
from app.query.services.execution_handler import QueryExecutionHandler
from app.query.services.executor import AnalysisQueryService, _csv_value
from app.query.services.guard import QueryGuardService

CONVERSATION_ID = UUID("99999999-9999-4999-8999-999999999999")
USER_ID = 7


# ---------------------------------------------------------------- 假的 Doris


class FakeOrig(Exception):
    """冒充驱动抛出的原始异常，只用来携带错误码与文案。"""


class FakeResult:
    """假游标结果：定列名、按批吐行、可关闭。"""

    def __init__(self, columns: tuple[str, ...], batches: list[list[tuple[Any, ...]]]) -> None:
        self._columns = columns
        self._batches = batches
        self.closed = False

    def keys(self) -> list[str]:
        """返回列名。"""
        return list(self._columns)

    async def partitions(self, size: int) -> AsyncGenerator[list[tuple[Any, ...]]]:
        """按批返回行。"""
        for rows in self._batches:
            yield rows

    async def close(self) -> None:
        """关闭游标。"""
        self.closed = True


class FakeConnection:
    """假连接：记录收到的 SQL，出错时按预设抛异常。"""

    def __init__(
        self,
        columns: tuple[str, ...] = (),
        batches: list[list[tuple[Any, ...]]] | None = None,
    ) -> None:
        self._columns = columns
        self._batches = batches or []
        self.sql: str | None = None
        self.options: dict[str, Any] = {}
        self.invalidated = False
        self.raise_error: Exception | None = None

    async def stream(self, statement: Any, *, execution_options: dict[str, Any]) -> FakeResult:
        """模拟 connection.stream。"""
        self.sql = str(statement)
        self.options = execution_options
        if self.raise_error is not None:
            raise self.raise_error
        return FakeResult(self._columns, self._batches)

    async def invalidate(self) -> None:
        """作废连接。"""
        self.invalidated = True


class SlowConnection(FakeConnection):
    """读批之前先挂住的连接，用来制造取消。"""

    async def stream(self, statement: Any, *, execution_options: dict[str, Any]) -> FakeResult:
        """返回一个永远等不到第一批的结果。"""
        self.sql = str(statement)

        class SlowResult(FakeResult):
            async def partitions(self, size: int) -> AsyncGenerator[list[tuple[Any, ...]]]:
                await asyncio.sleep(5)
                yield [(1,)]

        return SlowResult(self._columns, self._batches)


class FakeEngine:
    """假引擎：connect() 返回固定连接。"""

    def __init__(self, connection: FakeConnection) -> None:
        self._connection = connection

    def connect(self) -> Any:
        """返回一个异步上下文管理器。"""
        connection = self._connection

        class _Ctx:
            async def __aenter__(self) -> FakeConnection:
                return connection

            async def __aexit__(self, *args: object) -> None:
                return None

        return _Ctx()


class FakeClient:
    """冒充 DorisClientManager，只需要一个 engine 属性。"""

    def __init__(self, connection: FakeConnection) -> None:
        self.engine = FakeEngine(connection)


class FakeRegistry:
    """假连接池注册表：记录 key，返回固定连接。"""

    def __init__(self, connection: FakeConnection) -> None:
        self._connection = connection
        self.calls: list[tuple[str, str, str]] = []

    def get_or_create(self, role_name: str, query_user: str, password: str) -> FakeClient:
        """记录三元组并返回客户端。"""
        self.calls.append((role_name, query_user, password))
        return FakeClient(self._connection)


# ---------------------------------------------------------------- 假的产物仓


class FakeArtifactStore:
    """假沙箱门面：只实现 write_artifact，把内容留在内存里。"""

    def __init__(self) -> None:
        self.written: dict[str, bytes] = {}

    async def write_artifact(
        self,
        user_id: int,
        conversation_id: UUID,
        path: str,
        content: Any,
    ) -> str:
        """读走文件对象内容并返回沙箱内绝对路径。"""
        self.written[path] = content.read()
        return f"/data/{conversation_id}/{path}"


# ---------------------------------------------------------------- 假的身份库


class FakeSession:
    """假 PG 会话：只需要能 begin()。"""

    def begin(self) -> Any:
        """假事务。"""
        return nullcontext()


class FakeAuth:
    """假 PostgresClientManager。"""

    def session(self) -> Any:
        """返回假会话的上下文管理器。"""

        class _Ctx:
            async def __aenter__(self) -> FakeSession:
                return FakeSession()

            async def __aexit__(self, *args: object) -> None:
                return None

        return _Ctx()


class FakeIdentityService:
    """假身份服务：不查库，直接返回写死的查询身份。"""

    def __init__(self, repo: object) -> None:
        self._repo = repo

    async def get_query_principal(self, user_id: int, cipher: object) -> ResolvedQueryPrincipal:
        """返回按用户绑定的角色身份。"""
        return ResolvedQueryPrincipal(
            role_name="role_finance",
            query_user="q_finance",
            password="plain-secret",
        )


# ---------------------------------------------------------------- Guard


def show_guard() -> None:
    """Guard 的正例与负例。"""
    guard = QueryGuardService()
    cases = [
        "SELECT 1",
        "select  a , b from sales where dt = '2024-01-01' ;",
        "select a from sales -- 取一列",
        "WITH x AS (SELECT 1 AS a) SELECT a FROM x",
        "SHOW TABLES",
        "SHOW VARIABLES",
        "SELECT 1; SELECT 2",
        "",
        "INSERT INTO t VALUES (1)",
        "UPDATE t SET a = 1",
        "DROP TABLE t",
        "SELECT * FROM t FOR UPDATE",
        "SELECT /*+ SET_VAR(exec_mem_limit=1) */ 1",
        "SELECT sleep(3)",
        "SELECT load_file('/etc/passwd')",
        "SELECT 1 FROM",
    ]
    print("Guard 判定：")
    for sql in cases:
        result = guard.check(sql)
        shown = repr(sql) if sql else "<空>"
        if result.valid:
            print(f"  {shown:<58} valid  归一化 = {result.normalized_sql!r}")
        else:
            reason = result.issues[0].splitlines()[0]
            if len(reason) > 72:
                reason = reason[:69] + "..."
            print(f"  {shown:<58} 拒绝   {reason}")


# ---------------------------------------------------------------- Doris 仓库


async def _consume(connection: FakeConnection, options: QueryExecutionOptions) -> list[QueryBatch]:
    """把 stream 读干。"""
    repo = DorisQueryRepository(FakeClient(connection))  # type: ignore[arg-type]
    return [batch async for batch in repo.stream("SELECT 1", options)]


async def show_repository() -> None:
    """Doris 仓库：分批、空批、错误映射、取消。"""
    options = QueryExecutionOptions()
    print("\nDoris 分批：")
    connection = FakeConnection(("id", "name"), [[(1, "a"), (2, "b")], [(3, "c")]])
    batches = await _consume(connection, options)
    print(f"  批次数 = {len(batches)}，每批行数 = {[len(batch.rows) for batch in batches]}")
    print(f"  列名 = {batches[0].column_names}")
    print(f"  连接收到的 SQL = {connection.sql!r}")
    print(f"  execution_options = {connection.options}")

    empty_connection = FakeConnection(("id",), [])
    empty = await _consume(empty_connection, options)
    print(
        f"  零行时批次数 = {len(empty)}，列名 = {empty[0].column_names}，"
        f"行数 = {len(empty[0].rows)}"
    )

    print("\n错误映射：")
    denied = FakeConnection(("id",))
    denied.raise_error = DBAPIError(
        "SELECT 1",
        None,
        FakeOrig(1142, "SELECT command denied to user 'q'@'%' for table 't'"),
    )
    try:
        await _consume(denied, options)
    except QueryPermissionDeniedError as exc:
        print(f"  1142 -> {type(exc).__name__}: {exc}")

    wrapped = FakeConnection(("id",))
    wrapped.raise_error = DBAPIError(
        "SELECT 1",
        None,
        FakeOrig(
            1105,
            "errCode = 2, detailMessage = SELECT command denied to user 'q'@'%' for table 't'",
        ),
    )
    try:
        await _consume(wrapped, options)
    except QueryPermissionDeniedError as exc:
        print(f"  1105 包装 -> {type(exc).__name__}: {exc}")

    timed = FakeConnection(("id",))
    timed.raise_error = TimeoutError("Query timed out")
    try:
        await _consume(timed, options)
    except QueryExecutionTimeoutError as exc:
        print(f"  超时 -> {type(exc).__name__}: {exc}")

    other = FakeConnection(("id",))
    other.raise_error = DBAPIError("SELECT 1", None, FakeOrig(1064, "syntax error"))
    try:
        await _consume(other, options)
    except DBAPIError as exc:
        print(f"  其他 DBAPIError -> 原样抛出 {type(exc).__name__}")

    slow = SlowConnection(("id",))
    task = asyncio.create_task(_consume(slow, options))
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    print(f"  取消后连接已作废 = {slow.invalidated}")


# ---------------------------------------------------------------- 执行与落盘


ROWS: list[tuple[Any, ...]] = [
    (1, "普通文本", Decimal("12.50"), date(2024, 1, 1), True),
    (2, "=cmd|calc", Decimal("0.01"), date(2024, 2, 2), False),
    (3, "长" * 600, None, None, None),
    (4, None, None, None, None),
    (5, "e", Decimal(1), date(2024, 5, 5), True),
    (6, "f", Decimal(2), date(2024, 6, 6), True),
    (7, "g", Decimal(3), date(2024, 7, 7), True),
]


class RowsRepo:
    """按预设行产出单个批次。"""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    async def stream(self, sql: str, options: QueryExecutionOptions) -> AsyncGenerator[QueryBatch]:
        """产出一批。"""
        yield QueryBatch(
            column_names=("id", "name", "amount", "dt", "flag"),
            rows=tuple(self._rows),
        )


class DupRepo:
    """列名只差大小写。"""

    async def stream(self, sql: str, options: QueryExecutionOptions) -> AsyncGenerator[QueryBatch]:
        """产出一批。"""
        yield QueryBatch(column_names=("a", "A"), rows=((1, 2),))


class DriftRepo:
    """两批列结构不同。"""

    async def stream(self, sql: str, options: QueryExecutionOptions) -> AsyncGenerator[QueryBatch]:
        """产出两批。"""
        yield QueryBatch(column_names=("a",), rows=((1,),))
        yield QueryBatch(column_names=("b",), rows=((2,),))


class EmptyRepo:
    """一批都不产出。"""

    async def stream(self, sql: str, options: QueryExecutionOptions) -> AsyncGenerator[QueryBatch]:
        """什么都不给。"""
        if False:
            yield QueryBatch(column_names=(), rows=())


async def show_executor() -> None:
    """CSV 落盘、样例、类型转换与三种结构异常。"""
    print("\n查询结果落 CSV：")
    store = FakeArtifactStore()
    service = AnalysisQueryService(RowsRepo(ROWS), store, QueryExecutionOptions())  # type: ignore[arg-type]
    result = await service.execute(USER_ID, CONVERSATION_ID, "SELECT 1", purpose="月度 销售/汇总")
    print(f"  产物路径 = {result.path}")
    print(f"  列名 = {result.columns}，行数 = {result.row_count}，样例条数 = {len(result.sample)}")
    print(f"  样例第一行 = {result.sample[0]}")
    long_sample = result.sample[2]["name"]
    print(f"  长文本样例长度 = {len(long_sample)}，结尾 = {long_sample[-1]!r}")

    csv_text = next(iter(store.written.values())).decode("utf-8")
    lines = csv_text.splitlines()
    print(f"  CSV 行数（含表头） = {len(lines)}")
    print(f"  CSV 表头 = {lines[0]}")
    print(f"  公式单元格已转义 = {lines[2].split(',')[1]!r}")
    print(f"  空值写成空字符串 = {lines[4]!r}")
    print(f"  日期写成 ISO 文本 = {lines[1].split(',')[3]!r}")

    print("\n结果结构异常：")
    for repo, label in (
        (DupRepo(), "列名重复（大小写不敏感）"),
        (DriftRepo(), "批次列结构不一致"),
        (EmptyRepo(), "驱动没返回元数据"),
    ):
        service = AnalysisQueryService(repo, FakeArtifactStore(), QueryExecutionOptions())  # type: ignore[arg-type]
        try:
            await service.execute(USER_ID, CONVERSATION_ID, "SELECT 1", purpose="x")
        except QueryResultShapeError as exc:
            print(f"  {label} -> {exc}")


# ---------------------------------------------------------------- 执行入口


async def show_handler() -> None:
    """执行入口的三段式：身份 -> 校验 -> 角色连接池。"""
    print("\n执行入口：")
    connection = FakeConnection(("n",), [[(1,)]])
    registry = FakeRegistry(connection)
    original = handler_module.IdentityService
    handler_module.IdentityService = FakeIdentityService  # type: ignore[assignment]
    try:
        handler = QueryExecutionHandler(
            FakeArtifactStore(),  # type: ignore[arg-type]
            FakeAuth(),  # type: ignore[arg-type]
            registry,  # type: ignore[arg-type]
        )
        result: AnalysisQueryResult = await handler.execute(
            USER_ID, CONVERSATION_ID, "select  1 as n  ;", purpose="计数"
        )
        print(f"  连接池收到的 SQL = {connection.sql!r}")
        print(f"  连接池 key = {registry.calls}")
        print(f"  产物 = {result.path}，行数 = {result.row_count}")

        try:
            await handler.execute(USER_ID, CONVERSATION_ID, "DELETE FROM t", purpose="误操作")
        except QueryRejectedError as exc:
            print(f"  非法 SQL -> {type(exc).__name__}: {exc}")
            print(f"  异常上的校验结果 = valid={exc.result.valid}, issues={exc.result.issues}")
    finally:
        handler_module.IdentityService = original  # type: ignore[assignment]


# ---------------------------------------------------------------- 单元格取值


def show_cells() -> None:
    """二进制、嵌套、布尔与公式的值转换。"""
    print("\n单元格取值：")
    binary = _csv_value(b"\x00\x01\xff")
    print(f"  bytes  -> {binary}")
    print(f"  dict   -> {_csv_value({'k': Decimal('1.50')})}")
    print(f"  bool   -> {_csv_value(True)!r}")
    print(f"  空白开头的公式 -> {_csv_value('  =1+1')!r}")
    print(f"  中文原样保留 -> {_csv_value('销售汇总')!r}")


async def main() -> None:
    """依次验证五个部分。"""
    show_guard()
    await show_repository()
    await show_executor()
    await show_handler()
    show_cells()


if __name__ == "__main__":
    asyncio.run(main())
