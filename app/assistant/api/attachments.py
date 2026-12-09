"""会话产物下载路由。"""

import mimetypes
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter
from fastapi.responses import Response

from app.assistant.api.dependencies import AttachmentServiceDep
from app.identity.api.dependencies import CurrentUserDep

router = APIRouter(tags=["attachment"])


@router.get("/get")
async def api_get_attachment(
    conversation_id: UUID,
    f_path: str,
    service: AttachmentServiceDep,
    current_user: CurrentUserDep,
) -> Response:
    """获取当前会话工作区中的附件文件。"""
    # 被谁调：前端下载 Agent 交付产物时发起 GET /api/v1/chat/attachment/get——
    #         每次下载一次
    # 参数：
    #   conversation_id: UUID —— 会话 ID，查询参数；f_path: str —— 容器内文件路径，
    #   查询参数
    #   service: AttachmentServiceDep —— 注入的附件下载用例（dependencies.py 组装）
    #   current_user: CurrentUserDep —— 登录态，鉴权后取 user_id
    # 返回：
    #   Response —— 二进制文件体；Content-Type 按扩展名猜测（猜不到用
    #   application/octet-stream），Content-Disposition 带经 RFC 5987 编码的文件名
    # 怎么做（下载 → 拼响应头）：
    #   1. service.download(user_id, conversation_id, f_path)：归属校验失败会抛错，
    #      由全局异常处理器转 problem+json
    #   2. mimetypes.guess_type(f_path) 猜 Content-Type；
    #   3. Content-Disposition 用 filename*=UTF-8'' + quote(文件名)——中文名
    #      不这样编码浏览器下载下来是百分号串
    #   数据流：service.download（沙箱卷）→ content + 响应头 → 浏览器另存为
    # 例：f_path="/workspace/销量分析.png" → media_type="image/png"，
    #     下载文件名"销量分析.png"
    user_id = current_user.id
    content = await service.download(user_id, conversation_id, f_path)
    # filename*=UTF-8'' 是 RFC 5987 的写法：中文文件名必须这样编码，
    # 否则浏览器下载下来是一串百分号
    media_type, _ = mimetypes.guess_type(f_path)
    return Response(
        content=content,
        media_type=media_type or "application/octet-stream",
        headers={
            "Content-Disposition": (
                f"attachment; filename*=UTF-8''{quote(Path(f_path).name)}"
            )
        },
    )
