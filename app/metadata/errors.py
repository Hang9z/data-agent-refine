"""元数据模块异常。

三个异常分两类：前两个继承 ProblemError，由全局异常处理器转成 problem+json；
最后一个继承 RuntimeError，不走 HTTP 响应通道，靠日志告警找人修数据。
"""

from http import HTTPStatus

from app.shared.errors.base import ProblemError


class InvalidMetadataError(ProblemError):
    """元数据内容未通过校验：YAML 结构错、引用不存在的表/字段、源表不存在。"""

    type = "invalid-metadata"
    title = "元数据校验失败"
    status = HTTPStatus.UNPROCESSABLE_ENTITY


class MetadataNotFoundError(ProblemError):
    """按名字查不到元数据。"""

    type = "metadata-not-found"
    title = "元数据不存在"
    status = HTTPStatus.NOT_FOUND


class CorruptedSemanticIndexDocumentError(RuntimeError):
    """在线检索读取到无法反序列化的 Elasticsearch 文档。"""

    def __init__(
        self,
        *,
        resource_label: str,
        index_name: str,
        document_id: str,
    ) -> None:
        """保留结构化定位属性并生成人可读错误消息。"""
        self.index_name = index_name
        self.document_id = document_id
        super().__init__(
            f"{resource_label}文档损坏: index={index_name}, document_id={document_id}"
        )
