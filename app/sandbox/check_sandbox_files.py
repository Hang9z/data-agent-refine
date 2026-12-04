"""沙箱（一）自检：常量、路径校验、注入脚本、tar 归档。

不需要 Docker：archive 的落盘逻辑用内存假容器验证，
真实容器上的归档/上传在 03_07 的 check_sandbox_exec.py 里验。
在项目根目录执行：uv run python -m app.sandbox.check_sandbox_files
"""

import ast
import io
import posixpath
import tarfile
from collections.abc import Generator
from typing import Any, cast
from uuid import UUID

from docker.models.containers import Container

from app.sandbox import constants, scripts
from app.sandbox.archive import SandboxArchiveStore, _IteratorReader
from app.sandbox.errors import SandboxPathError
from app.sandbox.paths import (
    conversation_relative_path,
    conversation_workspace_path,
    normalize_attachment_path,
    resolve_sandbox_path,
)

CONVERSATION_ID = UUID("6f1d1f11-8a5e-4a3e-9a1f-1d3c9b7e2a40")


class FakeArchiveResponse:
    """假 archive 响应：按 17 字节小块吐数据，专门验证跨块拼接。"""

    def __init__(self, payload: bytes) -> None:
        self.raw = self
        self._payload = payload
        self.closed = False

    def stream(self, amt: int, decode_content: bool = False) -> Generator[bytes]:
        """固定切 17 字节一块：块比 tar 头还小，_IteratorReader 的拼接才真的被验到。"""
        for index in range(0, len(self._payload), 17):
            yield self._payload[index : index + 17]

    def close(self) -> None:
        """关闭响应。"""
        self.closed = True


class FakeArchiveApi:
    """假 APIClient：只实现归档层用到的那三个方法。"""

    def __init__(self, container: "FakeContainer") -> None:
        self.container = container

    def _url(self, template: str, *args: Any) -> str:
        """拼 API 路径。"""
        return template.format(*args)

    def _get(self, url: str, **kwargs: Any) -> FakeArchiveResponse:
        """返回 archive 响应；路径不存在时按 KeyError 暴露出来。"""
        return FakeArchiveResponse(self.container.archive_bytes(kwargs["params"]["path"]))

    def _raise_for_status(self, response: FakeArchiveResponse) -> None:
        """假容器没有 HTTP 状态码，什么都不做。"""


class FakeContainer:
    """只实现 put_archive / archive 读取的内存容器，用来验证 tar 构造与解析。"""

    def __init__(self) -> None:
        self.id = "cid-files"
        self.archives: dict[str, bytes] = {}
        # 路径 -> (TarInfo, 内容)：模拟容器内文件系统，供 get_archive 按路径取单个条目
        self.files: dict[str, tuple[tarfile.TarInfo, bytes]] = {}
        self.api = FakeArchiveApi(self)
        self.client = type("FakeClient", (), {"api": self.api})()

    def put_archive(self, path: str, data: Any) -> bool:
        """记录宿主侧生成的 tar 原始字节，并把条目登记成"容器内文件"。"""
        payload = data.read()
        self.archives[path] = payload
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as tar:
            for info in tar.getmembers():
                extracted = tar.extractfile(info) if info.isreg() else None
                self.files[posixpath.join(path, info.name.rstrip("/"))] = (
                    info,
                    extracted.read() if extracted is not None else b"",
                )
        return True

    def archive_bytes(self, path: str) -> bytes:
        """按路径打一个只含该条目的 tar。"""
        info, content = self.files[path]
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            tar.addfile(info, io.BytesIO(content) if info.isreg() else None)
        return buffer.getvalue()

    def get_archive(self, path: str) -> tuple[list[bytes], dict[str, Any]]:
        """按块返回指定路径的单个条目，模拟 Docker 的流式响应。"""
        payload = self.archive_bytes(path)
        # 故意切成两块：验证 _IteratorReader 能跨块拼出完整 tar
        return [payload[:17], payload[17:]], {"name": path}


def show_path_cases() -> None:
    """路径校验：合法值应通过，非法值应抛 SandboxPathError。"""
    accepted = [
        "report.csv",
        "data/2026/10/result.csv",
        "中文 目录/输出 文件.xlsx",
        "./a/b.txt",
    ]
    rejected = [
        "/etc/passwd",
        "~/secret",
        "a/../../b",
        "../outside.txt",
        "a\\b.txt",
        "bad\x01name.txt",
        "",
    ]
    print("附件相对路径：")
    for path in accepted:
        print(f"  通过 {path!r} -> {normalize_attachment_path(path)!r}")
    for path in rejected:
        try:
            normalize_attachment_path(path)
        except SandboxPathError:
            print(f"  拒绝 {path!r}")
        else:
            print(f"  误放行 {path!r}")

    print("会话内路径解析：")
    workspace = conversation_workspace_path(CONVERSATION_ID)
    print(f"  工作区 = {workspace}")
    for raw in ("report.csv", "./sub/../report.csv", "/data/other/x.csv"):
        resolved = resolve_sandbox_path(raw, workspace)
        try:
            relative = conversation_relative_path(resolved, CONVERSATION_ID)
        except SandboxPathError:
            relative = "<越界，拒绝>"
        print(f"  {raw!r} -> {resolved} -> {relative}")

    print("路径穿越：")
    escape = posixpath.join(workspace, "../../etc/passwd")
    try:
        conversation_relative_path(escape, CONVERSATION_ID)
    except SandboxPathError:
        print(f"  {escape} -> 拒绝")
    else:
        print(f"  {escape} -> 误放行")


def show_injected_scripts() -> None:
    """注入容器的四段脚本必须是合法 Python，并打印体量。"""
    payloads = {
        "_SHELL_JOB_WRAPPER_SCRIPT": scripts._SHELL_JOB_WRAPPER_SCRIPT,
        "_CANCEL_SHELL_JOB_SCRIPT": scripts._CANCEL_SHELL_JOB_SCRIPT,
        "_COMMIT_UPLOAD_SCRIPT": scripts._COMMIT_UPLOAD_SCRIPT,
        "_LARGE_EDIT_SCRIPT": scripts._LARGE_EDIT_SCRIPT,
    }
    print("注入脚本：")
    for name, source in payloads.items():
        ast.parse(source)
        print(f"  {name} 语法通过 {len(source)} 字符 {len(source.splitlines())} 行")
    print(f"  启动标记 = {scripts._SHELL_JOB_STARTED_MARKER}")


def show_tar_roundtrip() -> None:
    """验证 tar 构造（属主/权限/大小写死）与流式解析。"""
    store = SandboxArchiveStore(max_file_bytes=1024)
    container = FakeContainer()
    typed_container = cast(Container, container)
    content = b"order_id,amount\nA001,99.50\n"
    store._put(
        typed_container,
        "/data/6f1d1f11-8a5e-4a3e-9a1f-1d3c9b7e2a40",
        [
            ("sub", 100_001, 100_001, 0o750),
        ],
        [
            (
                "sub/report.csv",
                100_001,
                100_001,
                0o640,
                io.BytesIO(content),
                len(content),
            )
        ],
    )
    archive = container.archives["/data/6f1d1f11-8a5e-4a3e-9a1f-1d3c9b7e2a40"]
    print(f"tar 字节数 = {len(archive)}")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        for info in tar.getmembers():
            kind = "dir " if info.isdir() else "file"
            print(
                f"  {kind} {info.name:<14} uid={info.uid} gid={info.gid} "
                f"mode={oct(info.mode)} size={info.size}"
            )

    read_back, member = store._read_file(
        typed_container,
        "/data/6f1d1f11-8a5e-4a3e-9a1f-1d3c9b7e2a40/sub/report.csv",
        1024,
    )
    print(f"  读回 {len(read_back)} 字节，属主 {member.uid}，内容一致 = {read_back == content}")

    chunks = io.BytesIO(archive)
    reader = _IteratorReader(iter([chunks.read(100), chunks.read()]))
    print(f"  迭代器适配器读出 {len(reader.read())} 字节")


def show_uid_allocation() -> None:
    """UID 分配：同种子稳定、同批不重复、都在允许区间。"""
    seed = CONVERSATION_ID.bytes
    first = SandboxArchiveStore._allocate_uid(seed, set())
    again = SandboxArchiveStore._allocate_uid(seed, set())
    used = {SandboxArchiveStore._allocate_uid(bytes([i]) * 16, set()) for i in range(200)}
    print("UID 分配：")
    print(f"  同种子稳定 = {first == again}，值 = {first}")
    print(f"  200 个会话得到 {len(used)} 个不同 UID，全部在区间内 = {all(100_000 <= uid <= 2_147_483_646 for uid in used)}")


def main() -> None:
    """依次打印四组检查结果。"""
    print("常量：")
    print(
        f"  镜像={constants.IMAGE} 网络={constants.NETWORK_MODE} "
        f"内存={constants.MEMORY_LIMIT} CPU={constants.NANO_CPUS / 1e9:g} 核 PID={constants.PIDS_LIMIT}"
    )
    print(
        f"  单文件上限={constants.MAX_FILE_BYTES // 1024 // 1024}MB "
        f"单会话上限={constants.MAX_USER_STORAGE_BYTES // 1024 // 1024 // 1024}GB "
        f"并发容器={constants.MAX_RUNNING_CONTAINERS}"
    )
    print()
    show_path_cases()
    print()
    show_injected_scripts()
    print()
    show_tar_roundtrip()
    print()
    show_uid_allocation()


if __name__ == "__main__":
    main()
