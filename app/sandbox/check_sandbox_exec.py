"""沙箱（三）自检：Docker 后端参数、命令执行、输出截断、Shell Job 状态机。

不需要 Docker：用一个假 Docker API 客户端接管 exec_create / exec_start / exec_inspect，
用一个内存文件表接管 put_archive / exec_run，容器内脚本的行为由命令前缀触发。
在项目根目录执行：uv run python -m app.sandbox.check_sandbox_exec
"""

import asyncio
import base64
import io
import json
import posixpath
import tarfile
from collections.abc import Generator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

from docker.models.containers import Container

from app.sandbox import constants
from app.sandbox.backend import DockerSandboxBackend
from app.sandbox.errors import SandboxPathError
from app.sandbox.paths import SANDBOX_STAGING_ROOT
from app.sandbox.scripts import (
    _CANCEL_SHELL_JOB_SCRIPT,
    _COMMIT_UPLOAD_SCRIPT,
    _SHELL_JOB_STARTED_MARKER,
    _SHELL_JOB_WRAPPER_SCRIPT,
)
from app.sandbox.shell_runner import _INLINE_OUTPUT_BYTES, _OUTPUT_TRUNCATION_MARKER

CONVERSATION_ID = UUID("44444444-4444-4444-8444-444444444444")
EXEC_UID = 104_321
WORKSPACE = f"/data/{CONVERSATION_ID}"
STAGING = f"{SANDBOX_STAGING_ROOT}/{CONVERSATION_ID}/{EXEC_UID}"


class FakeFs:
    """容器内的文件表：路径 -> 字节，另记一份属主与权限。"""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.meta: dict[str, tuple[int, int, int]] = {}
        self.dirs: set[str] = {"/data", WORKSPACE, STAGING, f"{WORKSPACE}/sub"}

    def put(self, path: str, content: bytes) -> None:
        self.files[path] = content

    def stat_path(self, text: str) -> str:
        """取出 stat 语句里的目标路径（shlex.quote 只有遇到空格才加引号）。"""
        marker = "stat -c %s -- "
        rest = text[text.rindex(marker) + len(marker) :]
        return rest.split(";")[0].strip().strip("'")


def _fill(size: int, unit: bytes = b"0123456789") -> bytes:
    """造一段可校验内容的定长字节串。"""
    return (unit * (size // len(unit) + 1))[:size]


class FakeApi:
    """假 Docker API：按命令形状分派到三种行为。"""

    def __init__(self, fs: FakeFs) -> None:
        self.fs = fs
        self.execs: dict[str, tuple[bytes, int | None]] = {}
        self.created: list[dict[str, Any]] = []
        self._seq = 0

    def exec_create(self, container_id, cmd, **kwargs):
        """记录创建参数的完整快照，供断言使用。"""
        command = [str(part) for part in cmd]
        self.created.append({"cmd": command, "container": container_id, **kwargs})
        self._seq += 1
        exec_id = f"exec-{self._seq}"
        self.execs[exec_id] = self._dispatch(command, kwargs)
        return {"Id": exec_id}

    def exec_start(self, exec_id, stream=True, demux=False):
        """把预先生成好的输出按块返回。"""
        output, _ = self.execs[exec_id]
        return (chunk for chunk in [output[i : i + 4096] for i in range(0, len(output), 4096)])

    def exec_inspect(self, exec_id):
        """返回退出码。"""
        _, exit_code = self.execs[exec_id]
        return {"ExitCode": exit_code}

    def _dispatch(self, cmd: list[str], kwargs: dict[str, object]) -> tuple[bytes, int | None]:
        if cmd[0] == "python3" and len(cmd) >= 3 and cmd[2] == _SHELL_JOB_WRAPPER_SCRIPT:
            return self._wrapper(cmd[3])
        if cmd[0] == "timeout" and ("head" in cmd or "tail" in cmd):
            return self._read(cmd)
        return self._command(cmd)

    def _wrapper(self, payload: str) -> tuple[bytes, int | None]:
        """模拟容器内包装脚本：落日志和控制文件，stdout 只吐启动标记。"""
        data = json.loads(base64.b64decode(payload))
        job_id = data["job_id"]
        command = data["command"]
        log_path = posixpath.join(
            data["workspace"], "large_tool_results/shell_jobs", f"{job_id}.log"
        )
        control_path = posixpath.join(data["staging"], "shell_jobs", f"{job_id}.json")
        if command.startswith("big:"):
            self.fs.put(log_path, _fill(300_000))
            control = {"status": "finished", "exit_code": 0, "output_truncated": True}
        elif command.startswith("fail:"):
            control = {"status": "failed", "exit_code": 2, "error": "python3: 语法错误"}
        elif command.startswith("nocontrol:"):
            return _SHELL_JOB_STARTED_MARKER.encode(), 0
        else:
            self.fs.put(log_path, b"hello from sandbox\n")
            control = {"status": "finished", "exit_code": 0, "output_truncated": False}
        self.fs.put(control_path, json.dumps(control).encode())
        return _SHELL_JOB_STARTED_MARKER.encode(), 0

    def _read(self, cmd: list[str]) -> tuple[bytes, int | None]:
        """模拟 head -c N / tail -c N。"""
        from_end = "tail" in cmd
        size = int(cmd[cmd.index("-c") + 1])
        path = cmd[-1]
        content = self.fs.files.get(path)
        if content is None:
            return b"", 1
        return (content[-size:] if from_end else content[:size]), 0

    def _command(self, cmd: list[str]) -> tuple[bytes, int | None]:
        """模拟 /bin/sh -lc 的那条命令：只认几个特征串。"""
        shell = cmd[-1]
        if "stat -c %s" in shell:
            path = self.fs.stat_path(shell)
            if path in self.fs.dirs:
                return b"", 45
            if path not in self.fs.files:
                return b"", 44
            return str(len(self.fs.files[path])).encode(), 0
        if "big" in shell:
            return _fill(200_000), 0
        if "boom" in shell:
            return b"boom\n", 3
        return b"hi\n", 0


class FakeContainer:
    """假容器：只实现 backend 用到的成员。"""

    def __init__(self, fs: FakeFs, api: FakeApi) -> None:
        self.id = "fake-container"
        self.status = "running"
        self.labels = {"dataagent.sandbox.user_id": "1"}
        self.client = SimpleNamespace(api=api)
        self.calls: list[dict[str, Any]] = []
        self._fs = fs

    def put_archive(self, path: str, data: io.BytesIO) -> bool:
        """解析 tar 并把条目按容器内路径登记。"""
        with tarfile.open(fileobj=data, mode="r") as archive:
            for member in archive.getmembers():
                content = archive.extractfile(member)
                assert content is not None
                self._fs.put(posixpath.join(path, member.name), content.read())
        return True

    def exec_run(self, cmd, **kwargs):
        """模拟 cat / rm / 提交上传脚本三种同步命令。"""
        command = [str(part) for part in cmd]
        self.last_exec = {"cmd": command, **kwargs}
        self.calls.append(self.last_exec)
        if "cat" in command:
            path = command[-1]
            content = self._fs.files.get(path)
            if content is None:
                return SimpleNamespace(exit_code=1, output=b"")
            return SimpleNamespace(exit_code=0, output=content)
        if command[0] == "rm":
            for path in command[command.index("--") + 1 :]:
                self._fs.files.pop(path, None)
            return SimpleNamespace(exit_code=0, output=b"")
        if command[0] == "python3" and command[2] == _COMMIT_UPLOAD_SCRIPT:
            payload = json.loads(base64.b64decode(command[3]))
            source = payload["source"]
            target = posixpath.join(payload["root"], payload["relative_target"])
            self._fs.put(target, self._fs.files.pop(source))
            self._fs.meta[target] = (
                payload["owner_uid"],
                payload["owner_gid"],
                payload["file_mode"],
            )
            return SimpleNamespace(exit_code=0, output=b"")
        return SimpleNamespace(exit_code=0, output=b"")


class FakeOwnership:
    """只记录活跃操作数的假租约，03_06 已在真 Redis 上验证过。"""

    def __init__(self) -> None:
        self.active = 0

    @contextmanager
    def operation(self, user_id: int, conversation_id: UUID) -> Generator[None]:
        """进入操作窗口，退出时计数归零。"""
        self.active += 1
        try:
            yield
        finally:
            self.active -= 1


def build_backend() -> tuple[DockerSandboxBackend, FakeFs, FakeApi, FakeContainer]:
    """组装一套不需要 Docker 的后端。"""
    fs = FakeFs()
    api = FakeApi(fs)
    container = FakeContainer(fs, api)
    backend = DockerSandboxBackend(
        user_id=1,
        conversation_id=CONVERSATION_ID,
        conversation_uid=EXEC_UID,
        ownership=FakeOwnership(),  # type: ignore[arg-type]
        touch=lambda: None,
        get_running_container=lambda cancel_event: cast(Container, container),
    )
    return backend, fs, api, container


def show_execute(backend: DockerSandboxBackend, api: FakeApi) -> None:
    """命令执行的参数、短输出、长输出截断。"""
    result = backend.execute("echo hi")
    created = api.created[-1]
    shell = created["cmd"][-1]
    print(f"  exit_code = {result.exit_code}，output = {result.output!r}")
    print(f"  执行身份 = {created['user']}，工作目录 = {created['workdir']}")
    print(f"  外层壳 = {created['cmd'][:3]}")
    print(f"  内层壳 = {shell}")
    print(f"  HOME = {created['environment']['HOME']}")

    big = backend.execute("big")
    marker = _OUTPUT_TRUNCATION_MARKER.decode()
    print(f"  20 万字节输出 -> 回传 {len(big.output)} 字符，truncated = {big.truncated}")
    print(f"  头尾各留 {(len(big.output) - len(marker)) // 2} 字符，中间是截断标记 = {marker.strip() in big.output}")

    boom = backend.execute("boom")
    print(f"  非 0 退出码 = {boom.exit_code}，output = {boom.output!r}")


def show_download(backend: DockerSandboxBackend, fs: FakeFs) -> None:
    """下载的四条分支：正常、不存在、是目录、超限。"""
    fs.put(f"{WORKSPACE}/report.csv", b"a,b\n1,2\n")
    fs.put(f"{WORKSPACE}/huge.csv", _fill(constants.MAX_FILE_BYTES + 1))
    responses = backend.download_files(
        ["report.csv", "missing.csv", "sub", "huge.csv", "~/.ssh/id_rsa"]
    )
    for response in responses:
        if response.content is not None:
            print(f"  {response.path} -> {len(response.content)} 字节 {response.content!r}")
        else:
            print(f"  {response.path} -> error = {response.error}")


def show_upload(backend: DockerSandboxBackend, fs: FakeFs, container: FakeContainer) -> None:
    """上传：暂存落盘 -> 受控脚本 chown 搬运 -> 清理暂存。"""
    response = backend.upload_fileobj("out/result.txt", io.BytesIO(b"v=42\n"))
    target = f"{WORKSPACE}/out/result.txt"
    print(f"  error = {response.error}，目标文件内容 = {fs.files.get(target)!r}")
    print(f"  目标文件属主/权限 = {fs.meta.get(target)}")
    print(f"  暂存目录已清空 = {[p for p in fs.files if p.startswith(STAGING)] == []}")
    shapes = [
        [part if len(part) < 40 else f"<{len(part)} 字符脚本>" for part in call["cmd"][:3]]
        for call in container.calls[-2:]
    ]
    print(f"  两次同步命令 = {shapes}")

    print(f"  超限文件 -> {backend.upload_fileobj('big.bin', io.BytesIO(_fill(constants.MAX_FILE_BYTES + 1))).error}")
    print(f"  越界路径 -> {backend.upload_fileobj('../other/x', io.BytesIO(b'x')).error}")
    try:
        backend._resolve_mutation_path("/data/other/secret")
    except SandboxPathError:
        print("  _resolve_mutation_path('/data/other/secret') 抛 SandboxPathError")


def show_shell(backend: DockerSandboxBackend, fs: FakeFs, container: FakeContainer) -> None:
    """Shell Job 四态：完成、内联截断、失败、无控制文件；外加取消参数。"""
    done = asyncio.run(backend.run_shell("echo hello"))
    print(f"  正常命令 -> status={done.status} exit={done.exit_code} output={done.output!r}")

    big = asyncio.run(backend.run_shell("big: 打一份大日志"))
    print(
        f"  大输出 -> status={big.status} inline_truncated={big.output_inline_truncated} "
        f"log_truncated={big.output_truncated} 回传 {len(big.output or '')} 字符"
    )
    print(f"  日志路径 = {big.output_path}")
    print(f"  日志仍在卷里 = {big.output_path is not None and any(p.endswith('.log') for p in fs.files)}")

    failed = asyncio.run(backend.run_shell("fail: 故意报错"))
    print(f"  失败 -> status={failed.status} exit={failed.exit_code} error={failed.error!r}")

    lost = asyncio.run(backend.run_shell("nocontrol: 控制文件丢了"))
    print(f"  无控制文件 -> status={lost.status} error={lost.error!r}")

    backend._shell_jobs.cancel("job_deadbeef")
    cancel_cmd = container.last_exec["cmd"]
    print(f"  取消命令形状 = {cancel_cmd[:5]} + [脚本, 控制文件, 宽限秒]")
    print(f"  控制文件 = staging/shell_jobs/{posixpath.basename(cancel_cmd[-2])}")
    print(f"  取消身份 = user={container.last_exec['user']} privileged={container.last_exec['privileged']}")
    print(f"  取消脚本长度 = {len(_CANCEL_SHELL_JOB_SCRIPT)} 字符，宽限秒 = {cancel_cmd[-1]}")


def main() -> None:
    """依次验证执行、下载、上传、Shell Job。"""
    backend, fs, api, container = build_backend()
    print("命令执行：")
    show_execute(backend, api)
    print("\n下载：")
    show_download(backend, fs)
    print("\n上传：")
    show_upload(backend, fs, container)
    print("\nShell Job：")
    show_shell(backend, fs, container)
    print("\n内联上限 =", _INLINE_OUTPUT_BYTES, "字节；文件上限 =", constants.MAX_FILE_BYTES, "字节")


if __name__ == "__main__":
    main()
