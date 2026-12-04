"""沙箱真机冒烟：连一台真 Docker，跑通「建卷 → 建容器 → 上传 → 执行 → Shell Job → 取消 → 清理」。

默认连 conf/app_config.yaml 里的 sandbox.docker_host。为了不碰生产容器，
把 DEPLOYMENT_NAMESPACE 改成 verify，容器与卷的名字、标签都落在独立命名空间里。
在项目根目录执行：uv run python -m app.sandbox.check_sandbox_real
"""

import asyncio
import io
import time
from uuid import UUID

import docker
from docker.errors import DockerException, NotFound

from app.sandbox import constants
from app.sandbox.check_sandbox_manager import FakeOwnership
from app.sandbox.manager import DockerSandboxManager

USER_ID = 900_001
CONVERSATION_ID = UUID("77777777-7777-4777-8777-777777777777")
# 目标机的 Docker 24.0.9 只支持 API 1.43，docker-py 默认发的版本更高
_API_VERSION = "1.43"


def patch_transport() -> None:
    """两处只影响 SSH 传输的补丁，跑本机 unix socket 时都不需要。"""
    original_client = docker.DockerClient
    docker.DockerClient = lambda *a, **kw: original_client(*a, version=_API_VERSION, **kw)  # type: ignore[assignment]

    from app.sandbox import backend as backend_module
    from app.sandbox import docker_stream
    from app.sandbox import shell_runner as shell_module

    def safe_close(stream: object) -> None:
        """SSH 传输拿到的流不支持关闭，忽略这个异常即可。"""
        try:
            docker_stream.close_exec_stream(stream)  # type: ignore[arg-type]
        except DockerException:
            pass

    backend_module.close_exec_stream = safe_close  # type: ignore[assignment]
    shell_module.close_exec_stream = safe_close  # type: ignore[assignment]


async def smoke() -> None:
    """跑完整链路，最后无论如何都清理干净。"""
    constants.DEPLOYMENT_NAMESPACE = "verify"
    ownership = FakeOwnership()
    manager = DockerSandboxManager(ownership=ownership)
    await manager.init(start_cleanup=False)
    client = manager._get_client()
    container_name = manager._container_name(USER_ID)
    volume_name = manager._volume_name(USER_ID)
    print(f"  命名空间 = {constants.DEPLOYMENT_NAMESPACE}，容器 = {container_name}")
    print(f"  镜像摘要 = {(manager._container_spec or '')[:16]}...")

    try:
        backend = await manager.get_backend(USER_ID, CONVERSATION_ID)
        container = client.containers.get(container_name)
        print(f"  容器状态 = {container.status}（只创建不启动）")
        print(f"  会话 UID = {backend._execution_uid}，工作区 = {backend.workspace_dir}")

        result = await backend.aexecute("id -u; id -g; pwd")
        print(f"  执行身份与目录 = {result.output.split()}")
        result = await backend.aexecute("python3 -c \"print(sum(range(101)))\"")
        print(f"  python 计算 = {result.output.strip()}，exit = {result.exit_code}")

        path = await manager.write_artifact(
            USER_ID, CONVERSATION_ID, "report.csv", io.BytesIO(b"a,b\n1,2\n3,4\n")
        )
        content = await manager.download_file(USER_ID, CONVERSATION_ID, "report.csv")
        print(f"  上传后下载 = {content!r}")
        result = await backend.aexecute(f"stat -c '%u %a %s' {path}")
        print(f"  落盘 UID/权限/大小 = {result.output.strip()}")

        shell = await backend.run_shell("python3 -c \"print('shell ok')\"")
        print(f"  Shell Job = {shell.status}，输出 = {shell.output!r}")
        shell_uid = await backend.run_shell("id -u")
        print(f"  Shell Job 里的身份 = {(shell_uid.output or '').strip()}")

        big = await backend.run_shell("python3 -c \"print('x' * 300000)\"")
        print(
            f"  大输出 = {big.status}，回传 {len(big.output or '')} 字符，"
            f"inline_truncated = {big.output_inline_truncated}"
        )
        result = await backend.aexecute(f"wc -c < {big.output_path}")
        print(f"  完整日志字节数 = {result.output.strip()}")

        started = time.monotonic()
        task = asyncio.create_task(backend.run_shell("sleep 4242"))
        await asyncio.sleep(2)
        task.cancel()
        try:
            cancelled = await task
        except asyncio.CancelledError:
            cancelled = None
        elapsed = time.monotonic() - started
        print(f"  取消耗时 = {elapsed:.1f} 秒，结果 = {getattr(cancelled, 'status', 'CancelledError')}")
        # 容器主进程就是 sleep infinity，不能直接 grep sleep；
        # 用 comm 精确匹配进程名，再要求 cmdline 里带 4242，检查命令自己不会被算进去
        counter = (
            "n=0; for d in /proc/[0-9]*; do "
            'if grep -qa 4242 "$d/cmdline" 2>/dev/null; then '
            'case "$(cat "$d/comm" 2>/dev/null)" in sleep) n=$((n+1));; esac; fi; '
            "done; echo $n"
        )
        left = await backend.aexecute(counter)
        print(f"  残留的 sleep 4242 进程数 = {left.output.strip()}")

        result = await backend.aexecute("cat /etc/hostname > /tmp/ok && echo tmpfs-writable")
        print(f"  /tmp 可写 = {result.output.strip()}")
        result = await backend.aexecute("touch /root/x 2>&1 | head -1")
        print(f"  根目录写入 = {result.output.strip()}")
    finally:
        await manager.close()
        try:
            client.containers.get(container_name).remove(force=True)
        except NotFound:
            pass
        try:
            client.volumes.get(volume_name).remove(force=True)
        except NotFound:
            pass
        remaining = client.containers.list(
            all=True,
            filters={"label": f"dataagent.sandbox.deployment={constants.DEPLOYMENT_NAMESPACE}"},
        )
        print(f"  容器与卷已清理，远端剩余 verify 容器 = {len(remaining)}")
        client.close()


if __name__ == "__main__":
    patch_transport()
    asyncio.run(smoke())
