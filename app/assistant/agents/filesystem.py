# 文件：app/assistant/agents/filesystem.py
"""Agent 文件系统装配。"""

from deepagents import FilesystemMiddleware
from deepagents.backends import CompositeBackend, FilesystemBackend
from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware.filesystem import FilesystemPermission, FsToolName

from app.sandbox.backend import DockerSandboxBackend
from app.sandbox.paths import SandboxReadonlyMount
from app.shared.contracts.analysis import AgentType

_AGENT_SKILLS_MOUNT_ROOT = "/skills"


def agent_skills_mount_path(agent_type: AgentType) -> str:
    """返回指定 Agent 的技能路由路径。

    末尾带斜杠：CompositeBackend 的路由按前缀匹配，`/skills/analyst/` 不会
    误吞 `/skills/analyst2/...` 这种路径
    """
    # 被谁调：manager._build_specialists 给 analyst 配技能路由时调用一次
    # 参数：
    #   agent_type: AgentType —— 角色名（planner / explorer / analyst / reviewer），
    #   目前只有 _build_specialists 传硬编码 "analyst"
    # 返回：
    #   str —— 形如 "/skills/analyst/" 的路由路径，末尾带斜杠
    # 怎么做：模块常量 _AGENT_SKILLS_MOUNT_ROOT（"/skills"）+ 角色名 + "/" 拼 f-string；
    #         末尾斜杠是设计决策——CompositeBackend 按前缀匹配路由
    # 例：agent_type="analyst" → "/skills/analyst/"，
    #     路由不会误吞 /skills/analyst2/... 这种路径
    return f"{_AGENT_SKILLS_MOUNT_ROOT}/{agent_type}/"


def build_agent_filesystem(
    backend: DockerSandboxBackend,
    *,
    tools: list[FsToolName] | None = None,
    skill_mount: SandboxReadonlyMount | None = None,
) -> FilesystemMiddleware:
    """装配一个角色的文件系统：容器工作区 + 可选只读技能目录 → 文件工具中间件。

    调用方取返回值的 .backend 塞给 create_deep_agent
    """
    # 被谁调：每次编译图 4 次——Planner（tools=["read_file"]）+ 三个 Specialist；
    #         只有 analyst 传 skill_mount，其余三个传 None（没有技能目录）
    # 数据示例（analyst 这次调用）：
    #   backend.workspace_dir = "/data/6f1d..."      ← 容器内本会话工作目录（= "/data/" + 会话UUID，四个角色共用）
    #   skill_mount.source    = <项目>/resources/assistant/analyst/skills   ← 本机目录，文件真实住这
    #   skill_mount.target    = /skills/analyst/     ← Agent 文件树里的逻辑路径，agent 看到的位置
    workspace_dir = backend.workspace_dir  # "/data/6f1d..."——后面写进 system_prompt，也当 artifacts_root
    permissions: list[FilesystemPermission] = []
    routes: dict[str, BackendProtocol] = {}
    if skill_mount is not None:
        # 传 None 的角色（planner/explorer/reviewer）直接跳过整块：routes/permissions 留空，
        # 装配出来就是纯容器工作区；只有 analyst 进这里，把技能目录挂进逻辑文件树
        mount_path = f"{skill_mount.target.as_posix().rstrip('/')}/"
        # 路径规整：target 本来就是 "/skills/analyst/"，rstrip 再补一个斜杠 = 末尾恰好一个斜杠；
        # 路由按前缀匹配，带尾斜杠才不会误吞 "/skills/analyst2/..." 这种路径
        routes[mount_path] = FilesystemBackend(
            # routes = {"/skills/analyst/": FilesystemBackend(...)}
            root_dir=skill_mount.source,  # read_file("/skills/analyst/sql_window_fns.md")
            virtual_mode=True,  #   → 直接读本机 .../analyst/skills/sql_window_fns.md，不进容器
        )  # 这条路由与本机/远程 Docker 无关：技能读取只走 backend，不进容器
        permissions.append(
            FilesystemPermission(
                operations=["write"],
                paths=[f"{mount_path}**"],  # "/skills/analyst/**"
                mode="deny",  # 技能目录禁写：中间件层拦 LLM 写文件；容器里没有技能挂载，shell 也写不到宿主文件
            )
        )
    resolved_backend = CompositeBackend(
        # 把两个世界拼成一棵逻辑树：default 兜底其余所有路径，routes 按前缀分流
        default=backend,  # 容器那半边：/data/6f1d/... 读写走容器
        routes=routes,  # 本机那半边：/skills/analyst/ 前缀走 FilesystemBackend
        artifacts_root=workspace_dir,  # "/data/6f1d..."：deepagents 据此识别"交付产物"（用户能下载的文件）
    )
    # system_prompt 里的 {workspace_dir} 会插值成实际值：
    # 模型看到的是 "当前会话工作目录是 /data/6f1d..."，不是占位符
    return FilesystemMiddleware(
        backend=resolved_backend,
        system_prompt=f"""## 沙箱路径

当前会话工作目录是 `{workspace_dir}`。

- 文件工具和 `shell` 使用同一套容器路径：相对路径从当前会话工作目录解析，绝对路径直接使用。
- 所有 Agent 共用当前会话目录；写入或编辑文件时只能修改该目录，避免覆盖其他任务的同名文件。
- 跨 Agent 传递文件使用完整绝对路径。
- 内置技能位于只读 `/skills/...`。

## 文件交付

- 交付文件必须已写入当前会话目录并确认存在，使用工具返回或经 shell 确认的完整绝对路径。
- 每个交付标记独占一行：`[[DATAAGENT_ARTIFACT:<absolute_path>]]`。不要放在列表、表格或代码块中，文件用途在正文另行说明。
""",
        tools=tools if tools is not None else ["read_file", "write_file", "edit_file"],
        #     Planner 传 ["read_file"]（只读）；三个 Specialist 不传 → 默认读/写/改三件套
        _permissions=permissions,
    )
