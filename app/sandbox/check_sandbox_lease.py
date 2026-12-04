"""沙箱（二）自检：UID 租约、维护窗口、容器池回收。

租约走真 Redis（连不上就该报错，别拿假对象糊过去）；
容器池用假 Container，不需要 Docker。
在项目根目录执行：uv run python -m app.sandbox.check_sandbox_lease
"""

import threading
import time
from typing import Any, cast
from uuid import UUID

from redis import Redis

from app.sandbox import constants
from app.sandbox.errors import SandboxCapacityUnavailableError, SandboxDeletedError
from app.sandbox.ownership import RedisSandboxOwnership
from app.sandbox.runtime_pool import DockerRuntimePool

CONVERSATION_A = UUID("11111111-1111-4111-8111-111111111111")
CONVERSATION_B = UUID("22222222-2222-4222-8222-222222222222")


def reset_state() -> None:
    """清掉上一次运行留下的租约与墓碑。

    删除墓碑是持久键、没有 TTL，不清掉的话第二次运行一进来就被判"会话已删除"。
    只在自检脚本里做这件事，业务代码永远不删这个键。
    """
    redis = Redis.from_url(constants.OWNERSHIP_REDIS_URL, decode_responses=True)
    prefix = f"dataagent:sandbox:{constants.DEPLOYMENT_NAMESPACE}:"
    keys = list(redis.scan_iter(f"{prefix}*"))
    if keys:
        redis.delete(*keys)
    redis.close()
    print(f"清理上次残留的键 = {len(keys)} 个")


class FakeContainer:
    """只记录状态变化的假容器。"""

    def __init__(self, user_id: int, status: str = "exited") -> None:
        self.user_id = user_id
        self.status = status
        self.labels = {"dataagent.sandbox.user_id": str(user_id)}
        self.events: list[str] = []

    def start(self) -> None:
        self.status = "running"
        self.events.append("start")

    def stop(self, timeout: int = 10) -> None:
        self.status = "exited"
        self.events.append(f"stop({timeout})")

    def remove(self, force: bool = False) -> None:
        self.status = "removed"
        self.events.append(f"remove(force={force})")

    def reload(self) -> None:
        self.events.append("reload")


def show_leases(ownership: RedisSandboxOwnership) -> None:
    """运行时租约 + 操作租约 + 重入 + 墓碑。"""
    ownership.start_runtime()
    print("运行时租约：已启动")
    print(f"  操作前 is_user_active(1) = {ownership.is_user_active(1)}")

    with ownership.operation(1, CONVERSATION_A):
        print(f"  操作中 is_user_active(1) = {ownership.is_user_active(1)}")
        with ownership.operation(1, CONVERSATION_A):
            print("  嵌套第二次进入（重入）仍只有一个租约")
        print(f"  内层退出后 is_user_active(1) = {ownership.is_user_active(1)}")
    print(f"  全部退出后 is_user_active(1) = {ownership.is_user_active(1)}")

    ownership.touch(1, time.time())
    print(f"  last_activity(1) 有值 = {ownership.last_activity(1) > 0}")

    ownership.assert_available(1, CONVERSATION_A)
    print("  未删除时 assert_available 通过")
    ownership.mark_conversation_deleted(1, CONVERSATION_A)
    try:
        ownership.assert_available(1, CONVERSATION_A)
    except SandboxDeletedError:
        print("  打墓碑后 assert_available 抛 SandboxDeletedError")
    else:
        print("  墓碑没生效")


def show_maintenance_window(ownership: RedisSandboxOwnership) -> None:
    """维护窗口内新操作必须等待，窗口一关立刻登记成功。"""
    entered = threading.Event()
    finished = threading.Event()

    def worker() -> None:
        with ownership.operation(2, CONVERSATION_B):
            entered.set()
        finished.set()

    with ownership.conversation_maintenance(2, CONVERSATION_B):
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        time.sleep(0.5)
        blocked = not entered.is_set()
        print(f"  维护窗口内新操作被挡住 = {blocked}")
    thread.join(timeout=5)
    print(f"  窗口关闭后操作完成 = {finished.is_set()}")


def show_pool(ownership: RedisSandboxOwnership) -> None:
    """容器池：满容量时停最久没活动的那个，回收分两档。"""
    containers = {user_id: FakeContainer(user_id, "running") for user_id in range(1, 9)}
    now = time.time()
    # 让 user 1 最久没活动、user 8 刚刚活动：池子打满时应该停 user 1
    for user_id in containers:
        ownership.touch(user_id, now - (9 - user_id) * 100)

    def get_or_create(user_id: int) -> FakeContainer:
        return containers.setdefault(user_id, FakeContainer(user_id))

    def get_existing(user_id: int) -> FakeContainer | None:
        return containers.get(user_id)

    def running() -> list[tuple[int, FakeContainer]]:
        return [
            (user_id, container)
            for user_id, container in containers.items()
            if container.status == "running"
        ]

    pool = DockerRuntimePool(
        cast(Any, ownership),
        get_or_create_container=cast(Any, get_or_create),
        get_existing_container=cast(Any, get_existing),
        running_containers=cast(Any, running),
    )
    print(f"  上限 = {constants.MAX_RUNNING_CONTAINERS} 个，当前运行 = {len(running())} 个")

    container = cast(FakeContainer, pool.get_running(9))
    print(f"  为新用户 9 启动容器 = {container.status}，事件 = {container.events}")
    print(f"  被停掉的是 user 1 = {'stop(10)' in containers[1].events}")
    print(f"  当前运行 = {len(running())} 个")

    print(f"  已运行的容器直接复用，事件不变 = {cast(FakeContainer, pool.get_running(2)).events}")

    # 空闲很久的用户：超过 IDLE_REMOVE 直接删
    ownership.touch(3, time.time() - constants.IDLE_REMOVE_SECONDS - 1)
    pool.cleanup_idle(3)
    print(f"  user 3 空闲超 1 小时 -> 事件 = {containers[3].events}")

    # 空闲 15 分钟：只停不删
    ownership.touch(4, time.time() - constants.IDLE_STOP_SECONDS - 60)
    pool.cleanup_idle(4)
    print(f"  user 4 空闲 11 分钟 -> 事件 = {containers[4].events}")

    # 刚活动过：什么都不做
    ownership.touch(5, time.time())
    pool.cleanup_idle(5)
    print(f"  user 5 刚活动 -> 事件 = {containers[5].events}")

    # 闲置超 1 小时但还持有操作租约：连维护门都不该进。
    # 进了门就会卡在 _wait_for_idle 等租约结束——把死线压到 2 秒，回归时能立刻暴露
    ownership.touch(6, time.time() - constants.IDLE_REMOVE_SECONDS - 1)
    saved_deadline = constants.OWNERSHIP_WAIT_TIMEOUT_SECONDS
    constants.OWNERSHIP_WAIT_TIMEOUT_SECONDS = 2
    started = time.monotonic()
    with ownership.operation(6, CONVERSATION_A):
        pool.cleanup_idle(6)
    elapsed = time.monotonic() - started
    constants.OWNERSHIP_WAIT_TIMEOUT_SECONDS = saved_deadline
    print(
        f"  user 6 闲置但持有租约 -> 事件 = {containers[6].events}，"
        f"耗时 {elapsed * 1000:.0f}ms"
    )

    # 全部都在活动中：8 个容器都占着操作租约，第 9 个用户只能拿到容量错误
    containers[10] = FakeContainer(10)
    for user_id in range(1, 9):
        containers[user_id].status = "running"
    leases = [ownership.operation(user_id, UUID(int=user_id)) for user_id in range(1, 9)]
    for lease in leases:
        lease.__enter__()
    try:
        try:
            pool.get_running(10)
        except SandboxCapacityUnavailableError as exc:
            print(f"  全部用户都在活动中 -> 新用户拿到异常 = {exc}")
        else:
            print("  容量已满却没报错")
    finally:
        for lease in reversed(leases):
            lease.__exit__(None, None, None)


def main() -> None:
    """依次验证租约、维护窗口、容器池。"""
    reset_state()
    ownership = RedisSandboxOwnership()
    try:
        show_leases(ownership)
        print()
        show_maintenance_window(ownership)
        print()
        show_pool(ownership)
    finally:
        with ownership.release_runtime() as last_runtime:
            print()
            print(f"释放运行时租约，是否已无存活运行时 = {last_runtime}")
        ownership.close()


if __name__ == "__main__":
    main()
