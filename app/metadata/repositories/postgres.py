"""PostgreSQL 元数据仓储层。

职责：封装四张元数据表（TableInfo / ColumnInfo / MetricInfo / ColumnMetric）的数据库读写逻辑；
仓储层不自行开启事务，事务由上层调用方通过 session.begin() 控制提交/回滚边界。
"""

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.metadata import errors as meta_error
from app.metadata.models.catalog import (
    ColumnInfo,
    ColumnMetric,
    ColumnReference,
    MetricInfo,
    TableInfo,
    column_key_reference,
)


class MetaPGRepo:
    """元数据 PG 仓储：统一管理表、字段、指标、指标-字段关联中间表的 CRUD。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定异步会话。"""
        self._session = session

    @property
    def session(self) -> AsyncSession:
        """对外暴露会话，给调用方开事务用。"""
        return self._session

    async def replace_catalog(
        self,
        tables: list[TableInfo],
        columns: list[ColumnInfo],
        metrics: list[MetricInfo],
    ) -> None:
        """全量替换整套元数据目录（先清后插，必须在调用方开启的事务内执行）。"""
        # 1. 按子表 -> 主表顺序清空旧元数据，避免触发外键约束
        for model in (
            ColumnMetric,
            ColumnInfo,
            MetricInfo,
            TableInfo,
        ):
            await self._session.execute(delete(model))

        # 2. 新增表主数据并 flush，使后续字段的外键在事务内有目标可挂
        self._session.add_all(tables)
        await self._session.flush()

        # 3. 处理字段循环/自引用外键：先置空插入并 flush，再回填引用关系
        references = [
            (item, item.reference_t_name, item.reference_c_name) for item in columns
        ]
        for item, _, _ in references:
            item.reference_t_name = None
            item.reference_c_name = None
        self._session.add_all(columns)
        await self._session.flush()

        for item, table_name, column_name in references:
            item.reference_t_name = table_name
            item.reference_c_name = column_name

        # 4. 新增指标主表记录并 flush
        self._session.add_all(metrics)
        await self._session.flush()

        # 5. 构建指标和字段的多对多中间表记录并 flush
        self._session.add_all(
            [
                ColumnMetric(
                    metric_name=metric.name,
                    t_name=reference["t_name"],
                    c_name=reference["c_name"],
                )
                for metric in metrics
                for reference in metric.relevant_columns
            ]
        )
        await self._session.flush()

    async def update_value_index_cursor(
        self,
        t_name: str,
        c_name: str,
        cursor_value: dict[str, object],
    ) -> None:
        """更新字段的取值索引增量水位。"""
        await self._session.execute(
            update(ColumnInfo)
            .where(ColumnInfo.t_name == t_name, ColumnInfo.name == c_name)
            .values(value_index_cursor_value=cursor_value)
        )

    async def list_table_infos(self) -> list[TableInfo]:
        """读全部表元数据，按表名升序排列。"""
        result = await self._session.scalars(select(TableInfo).order_by(TableInfo.name))
        return list(result.all())

    async def get_table_info(self, t_name: str) -> TableInfo:
        """按主键查单张表，查不到抛 MetadataNotFoundError。"""
        result = await self._session.get(TableInfo, t_name)
        if result:
            return result
        raise meta_error.MetadataNotFoundError(detail=f"未找到表元数据: {t_name}")

    async def list_column_infos(self) -> list[ColumnInfo]:
        """读全部字段元数据，按 (表名, 字段名) 升序排列。"""
        result = await self._session.scalars(
            select(ColumnInfo).order_by(ColumnInfo.t_name, ColumnInfo.name)
        )
        return list(result.all())

    async def get_column_info(self, t_name: str, c_name: str) -> ColumnInfo:
        """按复合主键查单个字段，查不到抛 MetadataNotFoundError。"""
        result = await self._session.get(ColumnInfo, (t_name, c_name))
        if result:
            return result
        raise meta_error.MetadataNotFoundError(
            detail=f"未找到字段元数据: {t_name}.{c_name}"
        )

    async def list_metric_infos(self) -> list[MetricInfo]:
        """读全部指标并批量回填 relevant_columns。"""
        result = await self._session.scalars(
            select(MetricInfo).order_by(MetricInfo.name)
        )
        metric_infos = list(result.all())
        await self._load_metric_references(metric_infos)
        return metric_infos

    async def _load_metric_references(self, metric_infos: list[MetricInfo]) -> None:
        """一次 IN 查询批量回填指标的 relevant_columns，避免 N+1 查询。"""
        references_by_metric: dict[str, list[ColumnReference]] = {
            metric_info.name: [] for metric_info in metric_infos
        }
        if not references_by_metric:
            return

        result = await self._session.scalars(
            select(ColumnMetric)
            .where(ColumnMetric.metric_name.in_(references_by_metric))
            .order_by(
                ColumnMetric.metric_name,
                ColumnMetric.t_name,
                ColumnMetric.c_name,
            )
        )
        for relation in result:
            references_by_metric[relation.metric_name].append(
                column_key_reference((relation.t_name, relation.c_name))
            )

        for metric_info in metric_infos:
            metric_info.relevant_columns = references_by_metric[metric_info.name]
