# 文件：app/sandbox/check_sandbox_archive.py
"""归档读写善终自检：探测只读首条就 abort，读内容读到底再回池。

SSH Docker 下每条连接占一个 paramiko channel，善终分两路：
  _inspect_path 探测（drain=False）——拿到首条元数据就 close abort，
    目录里剩下几 MB 的内容一个字节都不传；
  _read_file 读内容（drain=True）——读到底再 release_conn 回池复用。
这个脚本用记数的假响应盯住两条路径的配平。
在项目根目录执行：uv run python -m app.sandbox.check_sandbox_archive
"""

import io
import tarfile
from typing import Any, cast

from docker.errors import NotFound
from docker.models.containers import Container

from app.sandbox.archive import SandboxArchiveStore


class FakeArchiveResponse:
    """假 archive 响应：raw.stream 分块吐数据，read/release_conn/close 各记一笔。"""

    def __init__(
        self,
        api: "FakeApi",
        payload: bytes | None,
        error: Exception | None,
    ) -> None:
        self.raw = self
        self._api = api
        self._payload = payload or b""
        self._error = error
        # 已消费到的位置：stream 和 read 共享，模拟 urllib3 的同一份底层缓冲
        self._pos = 0
        self.released = False
        self.closed = False

    def stream(self, amt: int, decode_content: bool = False) -> Any:
        """按块吐数据，模拟 urllib3 的分块读。"""
        while self._pos < len(self._payload):
            chunk = self._payload[self._pos : self._pos + amt]
            self._pos += len(chunk)
            yield chunk

    def read(self, amt: int = 65536) -> bytes:
        """从已消费位置继续读；到 EOF 返回 b\"\"，和真实 urllib3.read 一致。"""
        chunk = self._payload[self._pos : self._pos + amt]
        self._pos += len(chunk)
        return chunk

    def release_conn(self) -> None:
        """把连接放回池：真实实现里这步连接保持打开，下次归档 IO 直接复用。"""
        if not (self.released or self.closed):
            self._api.released += 1
        self.released = True

    def close(self) -> None:
        """关闭响应：abort 路径走这里，连接不复用。"""
        if not self.closed:
            self._api.closed += 1
        self.closed = True


class FakeApi:
    """假 APIClient：只实现归档层用到的三个方法，并统计开/回池/关次数。"""

    def __init__(self, container: "FakeContainer") -> None:
        self.container = container
        self.opened = 0
        self.released = 0
        self.closed = 0

    def _url(self, template: str, *args: Any) -> str:
        """拼 API 路径。"""
        return template.format(*args)

    def _get(self, url: str, **kwargs: Any) -> FakeArchiveResponse:
        """返回 archive 响应；路径不存在留给 _raise_for_status 抛。"""
        self.opened += 1
        path = kwargs["params"]["path"]
        try:
            return FakeArchiveResponse(self, self.container.archive_bytes(path), None)
        except NotFound as exc:
            return FakeArchiveResponse(self, None, exc)

    def _raise_for_status(self, response: FakeArchiveResponse) -> None:
        """把 _get 存下的错误抛出来，保持 docker 的行为。"""
        if response._error is not None:
            raise response._error


class FakeContainer:
    """内存文件表的假容器。"""

    def __init__(self) -> None:
        self.id = "cid-check"
        self.files: dict[str, bytes] = {}
        self.api = FakeApi(self)
        self.client = type("FakeClient", (), {"api": self.api})()

    def archive_bytes(self, path: str) -> bytes:
        """按路径打一个只含该条目的 tar。"""
        if path not in self.files:
            raise NotFound(f"找不到路径: {path}")
        content = self.files[path]
        buffer = io.BytesIO()
        info = tarfile.TarInfo(path.rsplit("/", 1)[-1])
        info.size = len(content)
        info.uid = info.gid = 100001
        info.mode = 0o640
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            tar.addfile(info, io.BytesIO(content))
        return buffer.getvalue()


def main() -> None:
    """跑用例，核对探测走 abort、读内容走回池。"""
    store = object.__new__(SandboxArchiveStore)
    container = FakeContainer()
    container.files["/data/6f1d/report.csv"] = b"col_a,col_b\n1,2\n"
    container.files["/data/6f1d/big.csv"] = b"x" * 5000
    api = container.api
    typed_container = cast(Container, container)

    print("路径探测（只读首条就 abort）：")
    info = store._inspect_path(typed_container, "/data/6f1d/report.csv")
    assert info is not None
    print(f"  探测存在的路径 -> {info.name} size={info.size} uid={info.uid}")

    missing = store._inspect_path(typed_container, "/data/6f1d/nope.csv")
    print(f"  探测不存在的路径 -> {missing}（NotFound 被吞成 None）")

    print("归档流（读文件内容，读到底回池）：")
    content, member = store._read_file(typed_container, "/data/6f1d/report.csv", 1024)
    print(f"  读文件内容 -> {content!r} size={member.size}")

    try:
        store._read_file(typed_container, "/data/6f1d/big.csv", 1024)
    except Exception as exc:  # noqa: BLE001
        print(f"  超限文件 -> {type(exc).__name__}")

    for _ in range(10):
        store._inspect_path(typed_container, "/data/6f1d/report.csv")
    print(
        f"  连续 10 次探测后：累计打开 {api.opened} 次，"
        f"回池 {api.released} 次，关闭 {api.closed} 次"
    )

    print("配平检查：")
    unfinished = api.opened - api.released - api.closed
    print(f"  未善终的响应 = {unfinished}（必须是 0：要么 abort 关闭要么回池）")
    if unfinished != 0:
        raise SystemExit("归档流有未善终的响应")


if __name__ == "__main__":
    main()
