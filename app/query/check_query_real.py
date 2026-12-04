"""查询真机冒烟：连真实 PostgreSQL（身份库）与 Doris（数据源）跑一遍执行链路。

不碰 Docker：产物仓用内存实现，只验证「身份解析 → Guard 校验 → 角色连接池 → 流式落 CSV」。
在项目根目录执行：uv run python -m app.query.check_query_real
"""

from contextlib import AsyncExitStack
from uuid import UUID

from app.query.check_query import FakeArtifactStore
from app.query.errors import QueryPermissionDeniedError, QueryRejectedError
from app.query.services.execution_handler import QueryExecutionHandler
from app.shared.async_runtime import run_async
from app.shared.clients.doris_client_manager import DorisQueryClientRegistry
from app.shared.clients.postgres_client_manager import PostgresClientManager
from app.shared.config.app_config import cfg
from app.shared.database.base import AuthBase

# 用户 3 绑定的角色只授权交易域，下面两条 SQL 一正一负
USER_ID = 3
CONVERSATION_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
IN_DOMAIN_SQL = (
    "SELECT delivery_id, delivery_no, delivery_direction, "
    "package_freight_amount, biz_date FROM dwd_trade_delivery_di LIMIT 5"
)
OUT_DOMAIN_SQL = "SELECT COUNT(*) AS n FROM dwd_traffic_page_view_di"


async def main() -> None:
    """依次验证 Guard 拒绝、正常查询、越权查询。"""
    async with AsyncExitStack() as stack:
        auth = PostgresClientManager(cfg.auth_postgresql, AuthBase)
        stack.push_async_callback(auth.close)
        doris = DorisQueryClientRegistry(cfg.doris)
        stack.push_async_callback(doris.close)
        store = FakeArtifactStore()
        handler = QueryExecutionHandler(store, auth, doris)  # type: ignore[arg-type]

        try:
            await handler.execute(
                USER_ID,
                CONVERSATION_ID,
                "DELETE FROM dwd_trade_delivery_di",
                purpose="误操作",
            )
        except QueryRejectedError as exc:
            print(f"  Guard 拒绝 = {exc.result.issues[0]}")

        result = await handler.execute(
            USER_ID, CONVERSATION_ID, IN_DOMAIN_SQL, purpose="交易域抽样"
        )
        print(f"  本域查询列名 = {result.columns}")
        print(f"  本域查询行数 = {result.row_count}")
        print(f"  产物文件名 = {result.path.rsplit('/', 1)[-1]}")
        print(f"  样例第一行 = {result.sample[0] if result.sample else None}")

        csv_lines = next(iter(store.written.values())).decode("utf-8").splitlines()
        print(f"  CSV 表头 = {csv_lines[0]}")
        print(f"  CSV 第一行 = {csv_lines[1]}")

        try:
            await handler.execute(
                USER_ID, CONVERSATION_ID, OUT_DOMAIN_SQL, purpose="越权"
            )
        except QueryPermissionDeniedError as exc:
            print(f"  越权查询被拒 = {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    run_async(main())
