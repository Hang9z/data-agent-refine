"""沙箱（四）自检：统一门面的资源编排。

不需要 Docker：用假 Docker 客户端接管「镜像 / 卷 / 容器」三类资源，
容器的 put_archive / get_archive / exec_run 用内存文件表实现。
在项目根目录执行：uv run python -m app.sandbox.check_sandbox_manager
"""

import asyncio
import io
import posixpath
import tarfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, cast
from uuid import UUID

import docker
from docker.errors import ImageNotFound, NotFound
from loguru import logger

from app.sandbox import constants
from app.sandbox.errors import SandboxDeletedError, SandboxPathError
from app.sandbox.manager import DockerSandboxManager
from app.sandbox.paths import (
    conversation_workspace_path,
)

CONVERSATION_ID = UUID("55555555-5555-4555-8555-555555555555")
OTHER_CONVERSATION = UUID("66666666-6666-4666-8666-666666666666")
USER_ID = 7
IMAGE_ID = "sha256:9f2c1ab0"


class FakeOwnership:
    """内存版租约：只管三件事——墓碑、活动时间、活跃计数。"""

    def __init__(self) -> None:
        self.started = False
        self.closed = False
        self.deleted: set[tuple[int, str]] = set()
        self.activity: dict[int, float] = {}
        self.active = 0

    def start_runtime(self) -> None:
        """登记运行时。"""
        self.started = True

    @contextmanager
    def release_runtime(self) -> Generator[bool]:
        """释放运行时，返回是否已无存活进程（这里永远是自己最后一个）。"""
        yield True

    @contextmanager
    def capacity(self) -> Generator[None]:
        """全局容量锁。"""
        yield

    @contextmanager
    def user_mutation(self, user_id: int) -> Generator[None]:
        """用户级结构锁。"""
        yield

    def assert_available(self, user_id: int, conversation_id: UUID | None = None) -> None:
        """墓碑命中就拒绝。"""
        if conversation_id is not None and (user_id, str(conversation_id)) in self.deleted:
            raise SandboxDeletedError("会话沙箱已被删除")

    def mark_conversation_deleted(self, user_id: int, conversation_id: UUID) -> None:
        """打墓碑。"""
        self.deleted.add((user_id, str(conversation_id)))

    @contextmanager
    def operation(self, user_id: int, conversation_id: UUID) -> Generator[None]:
        """操作租约。"""
        self.active += 1
        try:
            yield
        finally:
            self.active -= 1

    @contextmanager
    def conversation_maintenance(self, user_id: int, conversation_id: UUID) -> Generator[None]:
        """会话维护窗口。"""
        yield

    @contextmanager
    def user_maintenance(self, user_id: int) -> Generator[None]:
        """用户维护窗口。"""
        yield

    def touch(self, user_id: int, activity_at: float) -> None:
        """更新活动时间。"""
        self.activity[user_id] = activity_at

    def last_activity(self, user_id: int) -> float:
        """读取活动时间。"""
        return self.activity.get(user_id, 0.0)

    def is_user_active(self, user_id: int) -> bool:
        """是否有活跃操作。"""
        return self.active > 0

    def close(self) -> None:
        """关闭。"""
        self.closed = True


class FakeVolume:
    """假数据卷。"""

    def __init__(self, name: str, driver: str, options: dict[str, str], labels: dict[str, str]) -> None:
        self.name = name
        self.attrs = {"Driver": driver, "Options": options, "Labels": labels}

    def reload(self) -> None:
        """对齐 docker-py 的刷新接口。"""
        return


class FakeContainer:
    """假容器：内存文件表 + 生命周期事件。"""

    def __init__(self, client: "FakeClient", name: str, labels: dict[str, str]) -> None:
        self.client = client
        self.name = name
        self.id = f"cid-{name}"
        self.labels = labels
        self.status = "created"
        self.events: list[str] = []
        self.files: dict[str, tuple[tarfile.TarInfo, bytes]] = {}
        self.spec: dict[str, Any] = {}
        self.image: str = ""

    def reload(self) -> None:
        """刷新状态。"""
        self.events.append("reload")

    def start(self) -> None:
        """启动。"""
        self.status = "running"
        self.events.append("start")

    def stop(self, timeout: int = 10) -> None:
        """停止。"""
        self.status = "exited"
        self.events.append(f"stop({timeout})")

    def remove(self, force: bool = False) -> None:
        """删除。"""
        self.status = "removed"
        self.events.append(f"remove(force={force})")
        self.client.containers.drop(self.name)

    def put_archive(self, path: str, data: Any) -> bool:
        """把 tar 条目登记成容器内文件。"""
        payload = data.read()
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as tar:
            for info in tar.getmembers():
                extracted = tar.extractfile(info) if info.isreg() else None
                self.files[posixpath.join(path, info.name.rstrip("/"))] = (
                    info,
                    extracted.read() if extracted is not None else b"",
                )
        return True

    def archive_bytes(self, path: str) -> bytes:
        """按路径打一个只含该条目的 tar；不存在就抛 NotFound。"""
        if path not in self.files:
            raise NotFound(f"找不到路径: {path}")
        info, content = self.files[path]
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            tar.addfile(info, io.BytesIO(content) if info.isreg() else None)
        return buffer.getvalue()

    def get_archive(self, path: str) -> tuple[list[bytes], dict[str, Any]]:
        """按路径返回字节块迭代结果，不存在就抛 NotFound。"""
        payload = self.archive_bytes(path)
        return [payload[:23], payload[23:]], {"name": path}

    def exec_run(self, cmd: Any, **kwargs: Any) -> Any:
        """只模拟归档层用到的 rm -rf。"""
        command = [str(part) for part in cmd]
        if command[0] == "rm":
            for target in command[command.index("--") + 1 :]:
                for path in [p for p in self.files if p == target or p.startswith(f"{target}/")]:
                    self.files.pop(path)
        return type("Result", (), {"exit_code": 0, "output": b""})()


class FakeContainers:
    """假容器集合。"""

    def __init__(self, client: "FakeClient") -> None:
        self._client = client
        self._items: dict[str, FakeContainer] = {}

    def get(self, name: str) -> FakeContainer:
        """按名字取容器。"""
        if name not in self._items:
            raise NotFound(f"找不到容器: {name}")
        return self._items[name]

    def create(self, image: str, name: str, labels: dict[str, str], **spec: Any) -> FakeContainer:
        """创建容器（不启动）。"""
        container = FakeContainer(self._client, name, dict(labels))
        container.spec = spec
        container.image = image
        self._items[name] = container
        return container

    def list(self, all: bool = False, filters: Any = None) -> list[FakeContainer]:
        """列出当前部署的容器。"""
        return list(self._items.values())

    def drop(self, name: str) -> None:
        """删除登记。"""
        self._items.pop(name, None)


class FakeVolumes:
    """假数据卷集合。"""

    def __init__(self) -> None:
        self._items: dict[str, FakeVolume] = {}

    def get(self, name: str) -> FakeVolume:
        """按名字取卷。"""
        if name not in self._items:
            raise NotFound(f"找不到卷: {name}")
        return self._items[name]

    def create(self, name: str, driver: str, driver_opts: dict[str, str], labels: dict[str, str]) -> FakeVolume:
        """创建卷。"""
        volume = FakeVolume(name, driver, dict(driver_opts), dict(labels))
        self._items[name] = volume
        return volume


class FakeImages:
    """假镜像仓库。"""

    def __init__(self, *, missing: bool) -> None:
        self._missing = missing

    def get(self, name: str) -> Any:
        """按名字取镜像。"""
        if self._missing:
            raise ImageNotFound(f"没有镜像: {name}")
        return type("Image", (), {"id": IMAGE_ID})()


class FakeArchiveResponse:
    """假 archive 响应：raw.stream 出字节块，close 记一笔。"""

    def __init__(self, payload: bytes | None, error: Exception | None) -> None:
        self.raw = self
        self._payload = payload
        self._error = error
        self.closed = False

    def stream(self, amt: int, decode_content: bool = False) -> Generator[bytes]:
        """按块吐数据，模拟 urllib3 的分块读。"""
        assert self._payload is not None
        for index in range(0, len(self._payload), amt):
            yield self._payload[index : index + amt]

    def close(self) -> None:
        """关闭响应；真实实现里这一步才会关掉底层连接。"""
        self.closed = True


class FakeApi:
    """假 APIClient：只需要归档层用到的那三个方法。"""

    def __init__(self, client: "FakeClient") -> None:
        self._client = client

    def _url(self, template: str, *args: Any) -> str:
        """拼 API 路径。"""
        return template.format(*args)

    def _get(self, url: str, **kwargs: Any) -> FakeArchiveResponse:
        """返回 archive 响应；路径不存在时不在这里抛，交给 _raise_for_status。"""
        container_id = url.split("/containers/")[1].split("/")[0]
        container = next(item for item in self._client.containers.list() if item.id == container_id)
        try:
            return FakeArchiveResponse(container.archive_bytes(kwargs["params"]["path"]), None)
        except NotFound as exc:
            return FakeArchiveResponse(None, exc)

    def _raise_for_status(self, response: FakeArchiveResponse) -> None:
        """把 _get 存下的错误抛出来，保持 docker 的行为。"""
        if response._error is not None:
            raise response._error



class FakeClient:
    """假 Docker 客户端。"""

    def __init__(self, *, image_missing: bool = False) -> None:
        self.containers = FakeContainers(self)
        self.volumes = FakeVolumes()
        self.images = FakeImages(missing=image_missing)
        self.api = FakeApi(self)
        self.closed = False

    def ping(self) -> bool:
        """连通性检查。"""
        return True

    def close(self) -> None:
        """关闭客户端。"""
        self.closed = True


def build_manager(client: FakeClient, ownership: FakeOwnership, **kwargs: Any) -> DockerSandboxManager:
    """绕过真实 Docker 初始化，直接把假客户端塞进管理器。"""
    manager = DockerSandboxManager(ownership=cast(Any, ownership), **kwargs)
    manager._client = cast(docker.DockerClient, client)
    manager._container_spec = manager._container_spec_digest(IMAGE_ID)
    manager._ownership_started = True
    return manager


def show_spec() -> None:
    """容器规格摘要：稳定、随镜像或规格参数变化。"""
    plain = DockerSandboxManager(ownership=cast(Any, FakeOwnership()))
    same = DockerSandboxManager(ownership=cast(Any, FakeOwnership()))
    base = plain._container_spec_digest(IMAGE_ID)
    print(f"  同一规格两次摘要一致 = {base == same._container_spec_digest(IMAGE_ID)}")
    print(f"  摘要 = {base[:16]}...")
    print(f"  换镜像 ID 后摘要变化 = {base != plain._container_spec_digest('sha256:other')}")
    print(f"  运行规格 = {sorted(plain._runtime_container_spec())}")


def show_init() -> None:
    """初始化：镜像缺失给可操作提示；正常路径下登记租约并算摘要。"""
    original_env = docker.from_env
    original_client = docker.DockerClient
    missing = DockerSandboxManager(ownership=FakeOwnership())
    # 配置里 sandbox.docker_host 有值时走 DockerClient，留空时走 from_env，两个都换掉
    docker.from_env = lambda *a, **k: FakeClient(image_missing=True)
    docker.DockerClient = lambda *a, **k: FakeClient(image_missing=True)
    try:
        missing._init_sync()
    except RuntimeError as exc:
        print(f"  镜像缺失 -> {exc}")

    ownership = FakeOwnership()
    manager = DockerSandboxManager(ownership=ownership)
    docker.from_env = lambda *a, **k: FakeClient()
    docker.DockerClient = lambda *a, **k: FakeClient()
    try:
        manager._initialize_runtime_sync()
    finally:
        docker.from_env = original_env
        docker.DockerClient = original_client
    print(f"  运行时已登记 = {ownership.started}，摘要已算出 = {manager._container_spec is not None}")
    manager._client = None


async def show_prepare(manager: DockerSandboxManager, client: FakeClient) -> None:
    """准备后端：建卷、建容器（不启动）、分配会话 UID。"""
    backend = await manager.get_backend(USER_ID, CONVERSATION_ID)
    container = client.containers.get(manager._container_name(USER_ID))
    volume = client.volumes.get(manager._volume_name(USER_ID))
    print(f"  卷 = {volume.name}，驱动 = {volume.attrs['Driver']}，标签数 = {len(volume.attrs['Labels'])}")
    print(f"  容器 = {container.name}，状态 = {container.status}（没启动）")
    print(f"  后端 id = {backend.id}")
    print(f"  工作区 = {backend.workspace_dir}，会话 UID = {backend._execution_uid}")

    again = await manager.get_backend(USER_ID, CONVERSATION_ID)
    print(f"  再次准备复用同一 UID = {again._execution_uid == backend._execution_uid}")
    print(f"  容器没被重建 = {container.events.count('remove(force=True)') == 0}")


async def show_artifacts(manager: DockerSandboxManager, client: FakeClient) -> None:
    """写产物 / 下载 / 越界。"""
    container = client.containers.get(manager._container_name(USER_ID))
    absolute = await manager.write_artifact(
        USER_ID, CONVERSATION_ID, "report.csv", io.BytesIO(b"a,b\n1,2\n")
    )
    info, content = container.files[absolute]
    print(f"  写产物绝对路径 = {absolute}")
    print(f"  落盘内容 = {content!r}，属主 = {info.uid}，权限 = {oct(info.mode)}")

    content_back = await manager.download_file(USER_ID, CONVERSATION_ID, "report.csv")
    print(f"  下载回来 = {content_back!r}")
    try:
        await manager.download_file(USER_ID, CONVERSATION_ID, "missing.csv")
    except FileNotFoundError:
        print("  不存在的文件 -> FileNotFoundError")
    try:
        await manager.write_artifact(USER_ID, CONVERSATION_ID, "../escape.csv", io.BytesIO(b"x"))
    except SandboxPathError:
        print("  越界上传 -> SandboxPathError")


async def show_resolve(manager: DockerSandboxManager) -> None:
    """产物引用：会话内、会话外、不存在。"""
    workspace = conversation_workspace_path(CONVERSATION_ID)
    inside = await manager.resolve_artifact(USER_ID, CONVERSATION_ID, f"{workspace}/report.csv")
    outside = await manager.resolve_artifact(USER_ID, CONVERSATION_ID, "/data/other/x.csv")
    missing = await manager.resolve_artifact(USER_ID, CONVERSATION_ID, f"{workspace}/nope.csv")
    print(f"  会话内文件 -> {inside!r}")
    print(f"  会话外路径 -> {outside!r}")
    print(f"  不存在的文件 -> {missing!r}")


async def show_delete(
    manager: DockerSandboxManager,
    client: FakeClient,
    ownership: FakeOwnership,
) -> None:
    """删除会话：先打墓碑、再删目录、容器留着。"""
    container = client.containers.get(manager._container_name(USER_ID))
    workspace = conversation_workspace_path(CONVERSATION_ID)
    await manager.delete_conversation(USER_ID, CONVERSATION_ID)
    print(f"  墓碑已写 = {(USER_ID, str(CONVERSATION_ID)) in ownership.deleted}")
    print(f"  工作区文件已清空 = {[p for p in container.files if p.startswith(workspace)] == []}")
    print(f"  容器仍在 = {container.status != 'removed'}")
    try:
        await manager.get_backend(USER_ID, CONVERSATION_ID)
    except SandboxDeletedError:
        print("  删完再取后端 -> SandboxDeletedError")


async def show_rebuild(
    manager: DockerSandboxManager,
    client: FakeClient,
    ownership: FakeOwnership,
) -> None:
    """规格摘要过期：旧容器被强制删除并重建。"""
    old = client.containers.get(manager._container_name(USER_ID))
    # 把旧容器的规格标签改成上一版，模拟"镜像或限额改过了"
    old.labels["dataagent.sandbox.spec"] = "旧规格摘要"
    await manager.get_backend(USER_ID, OTHER_CONVERSATION)
    new = client.containers.get(manager._container_name(USER_ID))
    print(f"  旧容器事件 = {old.events[-1] if old.events else '无'}")
    print(f"  容器对象已换新 = {new is not old}，新容器状态 = {new.status}")
    print(f"  新摘要就是当前摘要 = {new.labels.get('dataagent.sandbox.spec') == manager._container_spec}")
    ownership.deleted.clear()


async def show_cleanup(
    manager: DockerSandboxManager,
    client: FakeClient,
    ownership: FakeOwnership,
) -> None:
    """清理周期：一个用户失败不影响其他用户。"""
    now = time.time()
    for user_id in (101, 102):
        container = client.containers.create(
            "image", manager._container_name(user_id), {**manager._resource_labels(user_id)}
        )
        container.status = "running"
        ownership.touch(user_id, now - constants.IDLE_STOP_SECONDS - 30)
    broken = client.containers.get(manager._container_name(101))

    def boom(timeout: int = 10) -> None:
        raise RuntimeError("Docker 超时")

    broken.stop = boom  # type: ignore[method-assign]
    await manager._run_cleanup_cycle()
    print(f"  102 号容器 = {client.containers.get(manager._container_name(102)).events}")
    print(f"  连续失败计数 = {manager._cleanup_consecutive_failures}")
    for _ in range(constants.CLEANUP_FAILURE_ALERT_THRESHOLD):
        manager._record_cleanup_result(["boom"])
    print(f"  达到阈值后的计数 = {manager._cleanup_consecutive_failures}")
    del broken.stop  # 撤掉打桩，否则关闭时的 finalize 还会继续抛


async def show_close(manager: DockerSandboxManager, client: FakeClient, ownership: FakeOwnership) -> None:
    """关闭：停容器、关客户端、关租约。"""
    running = [c for c in client.containers.list() if c.status == "running"]
    await manager.close()
    print(f"  关闭前运行中 = {len(running)}，关闭后 = {len([c for c in client.containers.list() if c.status == 'running'])}")
    print(f"  Docker 客户端已关 = {client.closed}，租约已关 = {ownership.closed}")


async def main() -> None:
    """依次验证规格、初始化、准备、产物、删除、重建、清理、关闭。"""
    # 只留 error 级别、只留首行：清理失败是预期内的，完整堆栈会把输出淹掉
    logger.remove()
    logger.add(
        lambda message: print(f"  [log] {message.strip().splitlines()[0]}", file=__import__("sys").stderr),
        level="ERROR",
        format="{level} {message}",
    )
    print("容器规格：")
    show_spec()
    print("\n初始化：")
    show_init()

    ownership = FakeOwnership()
    client = FakeClient()
    manager = build_manager(client, ownership)
    await manager.init(start_cleanup=False)
    print("\n准备后端：")
    await show_prepare(manager, client)
    print("\n产物读写：")
    await show_artifacts(manager, client)
    print("\n产物引用：")
    await show_resolve(manager)
    print("\n删除会话：")
    await show_delete(manager, client, ownership)
    print("\n规格过期重建：")
    await show_rebuild(manager, client, ownership)
    print("\n清理周期：")
    await show_cleanup(manager, client, ownership)
    print("\n关闭：")
    await show_close(manager, client, ownership)


if __name__ == "__main__":
    asyncio.run(main())
